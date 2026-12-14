"""Terminal SQL commits survive a hard exit before the first memory acknowledgement."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from app.application.agent_orchestrator.run_knowledge import (
    RunKnowledge,
    reconcile_unavailable_terminal_memory,
)
from app.application.agent_orchestrator.run_models import AgentRun
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_task_context import scoped_personal_memory_id
from app.db.models import AIConversation, AIConversationSession
from app.db.models.user import Session
from app.domain.conversation.storage_scope import storage_scope
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.task_admission import admission_sessions as admission_sessions
from tests.test_application.test_terminal_memory_recall import (
    _confirm,
    _context,
    _goal,
    _open_memory_stores,
)


def _crash_worker():
    from types import SimpleNamespace

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.application import customer_app_service
    from app.application.agent_orchestrator import AgentOrchestrator
    from app.application.agent_runtime import pipeline
    from app.application.workflow.workflow_types import PlanGraph, WorkflowNode

    context, directory, crash_at = json.load(sys.stdin)
    factory = sessionmaker(bind=create_engine(os.environ["DATABASE_URL"]))
    customer_app_service.get_customers_session = factory
    repo = SQLAlchemyAgentRunRepository(session_factory=factory)

    def execute(step, *, runtime_context):
        with (Path(directory) / "executions").open("a") as log:
            log.write(step.step_id + "\n")
        if crash_at == "failed":
            return {"success": False, "message": "query failed"}
        raw = {"success": True, "data": [], "total": 0, "page": 1, "per_page": 20}
        return {"success": True, "data": [], "total": 0, "raw": raw}

    service = AgentOrchestrator(repository=repo, tool_executor=SimpleNamespace(execute=execute))
    capture = pipeline.record_run_outcome

    def lose_ack(**kwargs):
        receipt = capture(**kwargs)
        assert receipt["memory_status"] == "pending", receipt
        os._exit(71)

    def before_delivery(run):
        (Path(directory) / "run_id").write_text(run.run_id)
        if crash_at == "after_write":
            pipeline.record_run_outcome = lose_ack
            service._knowledge.remember_run_outcome_for(run)
        else:
            os._exit(71)

    service._remember_run_outcome_for = before_delivery
    plan = PlanGraph(
        plan_id="terminal-crash",
        intent="business_db_read",
        nodes=[
            WorkflowNode(
                node_id="read",
                tool_id="business_db",
                action="read",
                params={"entity": "customers"},
                idempotent=True,
            )
        ],
    )
    result = service.start_run_from_plan(
        user_id=str(context["user_id"]), message="查询客户", plan=plan, runtime_context=context
    )
    raise AssertionError((result.status, result.error, result.metadata.get("memory_feedback")))


@pytest.fixture(autouse=True)
def _isolated_memory(monkeypatch, tmp_path):
    monkeypatch.setenv("XCAGI_AGENT_RUNTIME_HOOKS", "1")
    monkeypatch.setenv("XCAGI_MEMORY_CAPTURE", "1")
    monkeypatch.setenv("XCAGI_USER_MEMORY_JSON_PATH", str(tmp_path / "authority.json"))
    monkeypatch.setenv("XCAGI_LONG_TERM_MEMORY_BACKEND", "legacy")
    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    monkeypatch.setenv("FHD_EMBEDDING_MODE", "hash")
    monkeypatch.setenv("XCAGI_MEMORY_RAG_MIN_SCORE", "0")


def _assert_scoped_feedback_turn(actor, context, feedback):
    with actor.factory() as db:
        scope = storage_scope(db, actor.user_id)
        assert (scope.owner, scope.tenant, scope.mod) == (
            actor.user_id,
            str(actor.tenant_id),
            str(context.get("mod_id") or context.get("active_mod_id") or ""),
        )
        session = (
            db.query(AIConversationSession).filter(scope.session(context["conversation_id"])).one()
        )
        messages = (
            db.query(AIConversation)
            .filter_by(session_id=session.session_id, user_id=str(actor.user_id))
            .order_by(AIConversation.id)
            .all()
        )
        assert session.message_count == 2
        assert len(messages) == db.query(AIConversation).count() == 2
        assert [message.role for message in messages] == ["user", "assistant"]
        for message, suffix in zip(messages, ("task", "result"), strict=True):
            metadata = json.loads(message.conversation_metadata)
            assert metadata["run_id"] == feedback["run_id"]
            assert metadata["feedback_id"] == feedback["feedback_id"]
            assert (
                metadata["idempotency_key"] == f"agent-feedback:{feedback['feedback_id']}:{suffix}"
            )


@pytest.mark.parametrize("crash_at", ["completed", "failed", "after_write"])
def test_first_delivery_restarts_only_the_original_memory_observer(
    monkeypatch, tmp_path, trusted_actor, crash_at
):
    actor = trusted_actor(role="admin")
    context = _context(actor, "terminal-crash")
    child = subprocess.run(
        [
            sys.executable,
            "-c",
            "from tests.test_application.test_terminal_memory_intent import _crash_worker; _crash_worker()",
        ],
        input=json.dumps([context, str(tmp_path), crash_at]),
        cwd=Path(__file__).resolve().parents[2],
        timeout=35,
        text=True,
        capture_output=True,
    )
    assert child.returncode == 71, child.stderr[-2000:]
    run_id = (tmp_path / "run_id").read_text()
    repo = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
    _open_memory_stores(monkeypatch, tmp_path)
    committed = repo.get(run_id)
    assert committed.status == ("failed" if crash_at == "failed" else "completed")
    assert committed.metadata["memory_feedback"]["memory_status"] == "queued"
    transitions = [event for event in committed.events if event.event_type == "run.state_changed"]
    if committed.status == "completed":
        assert transitions[-1].data["reason_code"] == "run.completed"
    executions = (tmp_path / "executions").read_text().splitlines()
    assert executions == [committed.steps[0].step_id]
    assert (
        reconcile_unavailable_terminal_memory(repository=repo, cursor={}, stopped=lambda: False)
        == 1
    )
    reopened = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
    assert (
        reconcile_unavailable_terminal_memory(repository=reopened, cursor={}, stopped=lambda: False)
        == 0
    )
    final = reopened.get(run_id)
    assert final.status == committed.status
    assert final.final_output == committed.final_output
    assert final.metadata["task_context"] == committed.metadata["task_context"]
    assert (tmp_path / "executions").read_text().splitlines() == executions
    feedback = final.metadata["memory_feedback"]
    assert feedback["feedback_id"] == committed.metadata["memory_feedback"]["feedback_id"]
    assert feedback["memory_status"] == "pending"
    assert feedback["conversation_status"] == "written"
    service = _open_memory_stores(monkeypatch, tmp_path)
    (memory,) = service.list_memories(scoped_personal_memory_id(context))
    assert memory["memory_id"] == feedback["memory_id"]
    assert memory["value"]["status"] == final.status
    _assert_scoped_feedback_turn(actor, context, feedback)
    if crash_at == "completed":
        next_actor = trusted_actor(user_id=actor.user_id, tenant_id=actor.tenant_id, role="admin")
        assert next_actor.session_id != actor.session_id
        assert (
            _goal(next_actor, "before-review", "business_db.read")["request"]["context_evidence"]
            == []
        )
        confirmation = _confirm(next_actor, memory["memory_id"])
        assert confirmation["success"]
        _open_memory_stores(monkeypatch, tmp_path)
        evidence = _goal(next_actor, "new-chat", "business_db.read")["request"]["context_evidence"]
        rag = next(item for item in evidence if item["source"] == "user_memory_rag")
        assert rag["owner_id"] == scoped_personal_memory_id(context)
        assert rag["hits"] == [
            {
                "metadata": {
                    "source_memory_id": memory["memory_id"],
                    "source_revision": confirmation["memory"]["revision"],
                }
            }
        ]
        assert "business_db.read" in rag["summary"]
        assert rag["omitted_count"] == 0


def _failure(actor):
    run = AgentRun(user_id=str(actor.user_id), message="原任务", status="failed")
    run.metadata.update(
        runtime_context=_context(actor, "original"),
        task_context={"task_id": "original-task", "root_run_id": run.run_id},
    )
    return run


def test_staged_memory_survives_repeated_recovery_and_cas_loss(
    monkeypatch, tmp_path, trusted_actor, admission_sessions
):
    actor = trusted_actor()
    service = _open_memory_stores(monkeypatch, tmp_path)
    repo = SQLAlchemyAgentRunRepository(session_factory=admission_sessions)
    run = _failure(actor)
    RunKnowledge(repo).stage_terminal_feedback(run)
    repo.save(run)
    owner = scoped_personal_memory_id(run.metadata["runtime_context"])
    assert not service.list_memories(owner)
    with monkeypatch.context() as lost:
        lost.setattr(repo, "save_if_unchanged", lambda *args: False)
        assert (
            reconcile_unavailable_terminal_memory(repository=repo, cursor={}, stopped=lambda: False)
            == 0
        )
    (candidate,) = service.list_memories(owner)
    restarted = SQLAlchemyAgentRunRepository(session_factory=admission_sessions)
    assert (
        reconcile_unavailable_terminal_memory(
            repository=restarted, cursor={}, stopped=lambda: False
        )
        == 1
    )
    feedback = restarted.get(run.run_id).metadata["memory_feedback"]
    assert feedback["memory_id"] == candidate["memory_id"]
    assert feedback["feedback_id"] == run.metadata["memory_feedback"]["feedback_id"]
    assert len(service.list_memories(owner)) == 1
    _assert_scoped_feedback_turn(actor, run.metadata["runtime_context"], feedback)


@pytest.mark.parametrize(
    "change",
    [
        "no_intent",
        "initial_opt_out",
        "unverified_success",
        "revoked",
        "hooks_disabled",
        "capture_disabled",
        "scope_changed",
        "message_changed",
        "original_event_missing",
        "task_changed",
    ],
)
def test_recovery_requires_the_original_authorized_source(
    monkeypatch, tmp_path, trusted_actor, change
):
    actor = trusted_actor()
    service = _open_memory_stores(monkeypatch, tmp_path)
    repo = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
    run = _failure(actor)
    ctx = run.metadata["runtime_context"]
    if change == "initial_opt_out":
        ctx["memory_capture_enabled"] = False
    if change == "unverified_success":
        run.status = "completed"
    if change != "no_intent":
        RunKnowledge(repo).stage_terminal_feedback(run)
    if change in {"no_intent", "initial_opt_out", "unverified_success"}:
        assert "memory_feedback" not in run.metadata
    else:
        assert run.metadata["memory_feedback"]["memory_status"] == "queued"
    if change == "original_event_missing":
        run.events.clear()
    elif change == "scope_changed":
        ctx.update(session_id="other", conversation_id="other")
    elif change == "task_changed":
        run.metadata["task_context"]["root_run_id"] = "different"
        run.metadata["memory_feedback"]["root_run_id"] = "different"
    elif change == "message_changed":
        run.message = "different task"
    repo.save(run)
    if change == "revoked":
        with actor.factory.begin() as db:
            db.delete(db.get(Session, actor.session_row_id))
    if change == "hooks_disabled":
        monkeypatch.setenv("XCAGI_AGENT_RUNTIME_HOOKS", "0")
    if change == "capture_disabled":
        monkeypatch.setenv("XCAGI_MEMORY_CAPTURE", "0")

    stopped = change in {"hooks_disabled", "capture_disabled", "revoked"}
    assert reconcile_unavailable_terminal_memory(
        repository=repo, cursor={}, stopped=lambda: False
    ) == int(stopped)
    if stopped:
        assert repo.get(run.run_id).metadata["memory_feedback"]["memory_status"] == "skipped"
    monkeypatch.setenv("XCAGI_AGENT_RUNTIME_HOOKS", "1")
    monkeypatch.setenv("XCAGI_MEMORY_CAPTURE", "1")
    assert (
        reconcile_unavailable_terminal_memory(repository=repo, cursor={}, stopped=lambda: False)
        == 0
    )
    assert not service.list_memories(scoped_personal_memory_id(ctx))
    with actor.factory() as db:
        assert db.query(AIConversation).count() == 0


@pytest.mark.parametrize("timing", ["before", "during_selection"])
def test_late_producer_preserves_a_stop_already_committed_by_the_dispatcher(
    monkeypatch, tmp_path, trusted_actor, timing
):
    actor = trusted_actor()
    service = _open_memory_stores(monkeypatch, tmp_path)
    repo = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
    run = _failure(actor)
    knowledge = RunKnowledge(repo)
    knowledge.stage_terminal_feedback(run)
    repo.save(run)

    def stop_delivery(*_):
        with monkeypatch.context() as stopped:
            stopped.setenv("XCAGI_MEMORY_CAPTURE", "0")
            assert (
                reconcile_unavailable_terminal_memory(
                    repository=repo, cursor={}, stopped=lambda: False
                )
                == 1
            )

    if timing == "before":
        stop_delivery()
    else:
        monkeypatch.setattr(
            "app.application.agent_orchestrator.plan_selection_feedback.propose_selection_learning",
            stop_delivery,
        )
    knowledge._write_terminal_memory(run)
    assert run.metadata["memory_feedback"] == repo.get(run.run_id).metadata["memory_feedback"]
    assert run.metadata["memory_feedback"]["memory_status"] == "skipped"
    assert not service.list_memories(scoped_personal_memory_id(run.metadata["runtime_context"]))
    with actor.factory() as db:
        assert db.query(AIConversation).count() == 0


def test_retry_rechecks_original_event_after_scan(monkeypatch, tmp_path, trusted_actor):
    actor = trusted_actor()
    service = _open_memory_stores(monkeypatch, tmp_path)
    repo = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
    run = _failure(actor)
    RunKnowledge(repo).stage_terminal_feedback(run)
    repo.save(run)
    original_get = repo.get
    reads = []

    def read(run_id):
        latest = original_get(run_id)
        reads.append(run_id)
        if len(reads) > 1:
            latest.events.clear()
        return latest

    monkeypatch.setattr(repo, "get", read)
    assert (
        reconcile_unavailable_terminal_memory(repository=repo, cursor={}, stopped=lambda: False)
        == 0
    )
    assert len(reads) >= 2
    assert not service.list_memories(scoped_personal_memory_id(run.metadata["runtime_context"]))
    with actor.factory() as db:
        assert db.query(AIConversation).count() == 0


def test_corrupt_queued_history_does_not_block_the_next_memory(
    monkeypatch, tmp_path, trusted_actor, admission_sessions
):
    from app.db.models.agent import AgentRunRecord

    actor = trusted_actor()
    service = _open_memory_stores(monkeypatch, tmp_path)
    repo = SQLAlchemyAgentRunRepository(session_factory=admission_sessions)
    runs = sorted((_failure(actor), _failure(actor)), key=lambda run: run.run_id)
    for run in runs:
        run.metadata["task_context"]["task_id"] = run.run_id
        RunKnowledge(repo).stage_terminal_feedback(run)
        repo.save(run)
    bad, good = runs
    with admission_sessions.begin() as db:
        row = db.get(AgentRunRecord, bad.run_id)
        payload = json.loads(row.payload_json)
        payload["metadata"]["plan_revision"] = {"superseded_step_ids": [{}]}
        row.payload_json = json.dumps(payload)

    assert (
        reconcile_unavailable_terminal_memory(repository=repo, cursor={}, stopped=lambda: False)
        == 1
    )
    assert repo.get(bad.run_id).metadata["memory_feedback"] == bad.metadata["memory_feedback"]
    feedback = repo.get(good.run_id).metadata["memory_feedback"]
    assert feedback["memory_status"] == "pending"
    (candidate,) = service.list_memories(
        scoped_personal_memory_id(good.metadata["runtime_context"])
    )
    assert candidate["memory_id"] == feedback["memory_id"]
