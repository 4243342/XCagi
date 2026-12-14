"""Original terminal delivery evidence survives outages and safe task retries."""

import json
from types import SimpleNamespace

import pytest

from app.application.agent_orchestrator import AgentOrchestrator
from app.application.agent_orchestrator.run_knowledge import (
    RunKnowledge,
    reconcile_unavailable_terminal_memory,
)
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_task_context import scoped_personal_memory_id
from app.application.workflow.workflow_types import PlanGraph, WorkflowNode
from app.db.models import AIConversation
from app.db.models.agent import AgentRunRecord
from app.domain.shared_services.conversation_service import lock_conversation_session
from tests.fixtures.backend_ci_isolation import trusted_actors_on_engine
from tests.fixtures.task_admission import admission_sessions as admission_sessions
from tests.test_application.test_terminal_memory_recall import _context, _open_memory_stores


@pytest.fixture
def actors(admission_sessions, monkeypatch):
    yield from trusted_actors_on_engine(admission_sessions.kw["bind"], monkeypatch)


@pytest.fixture(autouse=True)
def _isolated_memory(monkeypatch, tmp_path):
    monkeypatch.setenv("XCAGI_AGENT_RUNTIME_HOOKS", "1")
    monkeypatch.setenv("XCAGI_MEMORY_CAPTURE", "1")
    monkeypatch.setenv("XCAGI_USER_MEMORY_JSON_PATH", str(tmp_path / "authority.json"))
    monkeypatch.setenv("XCAGI_LONG_TERM_MEMORY_BACKEND", "legacy")
    monkeypatch.setenv("FHD_EMBEDDING_MODE", "hash")


@pytest.mark.parametrize(
    "change",
    [
        "unchanged",
        "message",
        "module",
        "revision",
        "missing_intent",
        "lost_digest",
        "damaged_context",
        "lost_both_digests",
        "different_event",
    ],
)
def test_recorded_intent_survives_a_failed_recovery(actors, monkeypatch, tmp_path, change):
    from app.application.agent_orchestrator.run_models import AgentRun

    actor = actors()
    context = _context(actor, "interrupted-retry")
    service = _open_memory_stores(monkeypatch, tmp_path)
    repo = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
    run = AgentRun(user_id=str(actor.user_id), message="原始任务", status="failed")
    run.metadata.update(
        runtime_context=context,
        task_context={"task_id": run.run_id, "root_run_id": run.run_id},
    )
    RunKnowledge(repo).stage_terminal_feedback(run)
    digest = run.metadata["memory_feedback"]["delivery_source_sha256"]
    repo.save(run)

    def scan():
        return reconcile_unavailable_terminal_memory(
            repository=SQLAlchemyAgentRunRepository(session_factory=actor.factory),
            cursor={},
            stopped=lambda: False,
        )

    def offline(**kwargs):
        raise TimeoutError("delivery interrupted")

    with monkeypatch.context() as outage:
        outage.setattr("app.application.agent_runtime.pipeline.record_run_outcome", offline)
        assert scan() == 1
        assert scan() == 0
    deferred = repo.get(run.run_id)
    receipt = deferred.metadata["memory_feedback"]
    assert receipt["memory_status"] == "unavailable"
    if change == "message":
        deferred.message = "修改后的任务"
    elif change == "module":
        deferred.metadata["runtime_context"]["active_mod_id"] = "another"
    elif change == "revision":
        deferred.metadata["plan_revision"] = {"history": []}
    repo.save(deferred)
    # Normal repository saves preserve prior events. Inject damage into the
    # isolated SQL snapshot so a fresh reader really sees the missing evidence.
    if change in {
        "missing_intent",
        "lost_digest",
        "damaged_context",
        "lost_both_digests",
        "different_event",
    }:
        with actor.factory.begin() as db:
            row = db.get(AgentRunRecord, run.run_id)
            payload = json.loads(row.payload_json)
            events = payload["events"]
            intent = next(e for e in events if e["event_type"] == "runtime.memory_writeback.queued")
            if change == "missing_intent":
                events.remove(intent)
            elif change == "damaged_context":
                payload["metadata"]["runtime_context"] = 42
            elif change == "different_event":
                intent["data"]["delivery_source_sha256"] = "altered"
            else:
                payload["metadata"]["memory_feedback"].pop("delivery_source_sha256", None)
                if change == "lost_both_digests":
                    events[-1]["data"].pop("delivery_source_sha256", None)
            row.payload_json = json.dumps(payload)
    delivered = change == "unchanged"
    assert scan() == int(delivered)
    assert scan() == 0
    assert len(service.list_memories(scoped_personal_memory_id(context))) == int(delivered)
    with actor.factory() as db:
        assert db.query(AIConversation).count() == 2 * int(delivered)
    if delivered:
        assert receipt.get("delivery_source_sha256") == digest
        assert repo.get(run.run_id).metadata["memory_feedback"]["delivery_source_sha256"] == digest


@pytest.mark.parametrize("first_delivery", ["queued", "unavailable", "acknowledged"])
def test_safe_retry_stages_a_new_terminal_delivery(actors, monkeypatch, tmp_path, first_delivery):
    actor = actors(role="admin")
    context = _context(actor, "safe-retry")
    context["_conversation_revision"] = 0
    with actor.factory.begin() as db:
        lock_conversation_session(
            db, session_id="safe-retry", user_id=actor.user_id, expected_revision=0, create=True
        )
    monkeypatch.setattr("app.application.customer_app_service.get_customers_session", actor.factory)
    memory = _open_memory_stores(monkeypatch, tmp_path)
    repo = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
    executions = []

    def execute(step, *, runtime_context):
        executions.append(step.step_id)
        if len(executions) == 1:
            return {"success": False, "message": "query failed"}
        raw = {"success": True, "data": [], "total": 0, "page": 1, "per_page": 20}
        return {"success": True, "data": [], "total": 0, "raw": raw}

    service = AgentOrchestrator(repository=repo, tool_executor=SimpleNamespace(execute=execute))
    # Observe the durable terminal commit before memory delivery on both attempts.
    monkeypatch.setattr(service, "_remember_run_outcome_for", lambda run: None)
    plan = PlanGraph(
        plan_id="terminal-retry",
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
    failed = service.start_run_from_plan(
        user_id=str(actor.user_id), message="查询客户", plan=plan, runtime_context=context
    )
    assert failed.status == "failed"
    original = repo.get(failed.run_id)
    original_feedback = original.metadata["memory_feedback"].copy()
    assert original_feedback["memory_status"] == "queued"
    original_intent = next(
        e.to_dict() for e in original.events if e.event_type == "runtime.memory_writeback.queued"
    )

    def scan():
        return reconcile_unavailable_terminal_memory(
            repository=SQLAlchemyAgentRunRepository(session_factory=actor.factory),
            cursor={},
            stopped=lambda: False,
        )

    def offline(**kwargs):
        raise TimeoutError("delivery interrupted")

    if first_delivery == "unavailable":
        with monkeypatch.context() as outage:
            outage.setattr("app.application.agent_runtime.pipeline.record_run_outcome", offline)
            assert scan() == 1
        assert repo.get(failed.run_id).metadata["memory_feedback"]["memory_status"] == "unavailable"
    elif first_delivery == "acknowledged":
        assert scan() == 1
        assert repo.get(failed.run_id).metadata["memory_feedback"]["memory_status"] == "pending"
    queued = service.retry_run(
        failed.run_id,
        requested_by=str(actor.user_id),
        authenticated_actor_binding=context["_actor_authorization"],
    )
    assert queued.status == "queued"
    completed = service.execute_dispatched_run(failed.run_id)
    assert completed.status == "completed", completed.error
    staged = repo.get(failed.run_id)
    feedback = staged.metadata["memory_feedback"]
    assert feedback["memory_status"] == "queued"
    assert feedback["feedback_id"] != original_feedback["feedback_id"]
    intents = [e for e in staged.events if e.event_type == "runtime.memory_writeback.queued"]
    assert len(intents) == 2
    assert intents[0].to_dict() == original_intent
    assert {key: intents[1].data[key] for key in feedback} == feedback
    assert scan() == 1
    assert scan() == 0
    delivered = repo.get(failed.run_id)
    assert delivered.metadata["memory_feedback"]["feedback_id"] == feedback["feedback_id"]
    assert delivered.metadata["memory_feedback"]["memory_status"] == "pending"
    assert len(executions) == 2
    assert executions[0] == executions[1]
    assert delivered.tool_calls == staged.tool_calls
    memories = memory.list_memories(scoped_personal_memory_id(context))
    assert len(memories) == 1 + (first_delivery == "acknowledged")
    successes = [item for item in memories if item["value"]["status"] == "completed"]
    assert len(successes) == 1
    with actor.factory() as db:
        assert db.query(AIConversation).count() == 2 * len(memories)
