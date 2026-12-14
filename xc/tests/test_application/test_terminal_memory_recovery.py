"""A new dispatcher may redeliver an existing failed memory receipt only."""

import pytest

from app.application.agent_orchestrator.run_knowledge import (
    RunKnowledge,
    reconcile_unavailable_terminal_memory,
)
from app.application.agent_orchestrator.run_models import AgentRun
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.task_dispatcher import AgentTaskDispatcher
from app.application.agent_orchestrator.task_execution_sql_repository import (
    SQLAlchemyTaskExecutionRepository,
)
from app.application.agent_task_context import scoped_personal_memory_id
from app.db.models import AIConversation, AIConversationSession
from app.db.models.user import Session
from app.domain.shared_services.conversation_service import ConversationService
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.test_application.test_agent_task_admission import (
    admission_sessions as admission_sessions,
)
from tests.test_application.test_terminal_memory_recall import _context, _open_memory_stores


def _assert_host_messages(actor, public_id, expected):
    # The public conversation ID is no longer the physical message foreign key.
    # These isolated stores contain only this turn. Count every row as well so
    # misplaced or duplicate deliveries cannot pass the zero-message cases.
    with actor.factory() as db:
        rows = db.query(AIConversation).all()
        assert len(rows) == expected
        for row in rows:
            session = row.session
            assert isinstance(session, AIConversationSession)
            assert session.public_session_id == public_id
            assert session.user_id == actor.user_id
            assert session.scope_tenant_id == str(actor.tenant_id)
            assert session.scope_mod_id == ""
            assert row.user_id == str(actor.user_id)


@pytest.mark.parametrize(
    ("unavailable", "after_restart"),
    [
        ("memory", "retry"),
        ("authority", "retry"),
        ("authority", "revoked"),
        ("conversation", "retry"),
        ("legacy_conversation", "retry"),
        ("delivery_before_write", "retry"),
        ("delivery_after_write", "retry"),
        ("delivery_before_write", "revoked"),
        ("memory", "revoked"),
        ("memory", "capture_disabled"),
        ("memory", "hooks_disabled"),
    ],
)
def test_restart_redelivers_only_recorded_terminal_failures(
    monkeypatch, tmp_path, trusted_actor, unavailable, after_restart
):
    actor = trusted_actor()
    _assert_restart_redelivery(
        monkeypatch, tmp_path, actor, actor.factory, unavailable, after_restart
    )


@pytest.mark.parametrize("admission_sessions", ["postgres"], indirect=True)
@pytest.mark.parametrize(
    ("unavailable", "after_restart"),
    [
        ("delivery_before_write", "retry"),
        ("delivery_after_write", "retry"),
        ("delivery_before_write", "revoked"),
    ],
)
def test_postgres_recovery_of_unconfirmed_delivery(
    monkeypatch, tmp_path, trusted_actor, admission_sessions, unavailable, after_restart
):
    _assert_restart_redelivery(
        monkeypatch, tmp_path, trusted_actor(), admission_sessions, unavailable, after_restart
    )


def _assert_restart_redelivery(
    monkeypatch, tmp_path, actor, ledger_sessions, unavailable, after_restart
):
    monkeypatch.setenv("XCAGI_AGENT_RUNTIME_HOOKS", "1")
    monkeypatch.setenv("XCAGI_MEMORY_CAPTURE", "1")
    monkeypatch.setenv("XCAGI_USER_MEMORY_JSON_PATH", str(tmp_path / "authority.json"))
    monkeypatch.setenv("XCAGI_LONG_TERM_MEMORY_BACKEND", "legacy")
    service = _open_memory_stores(monkeypatch, tmp_path)
    context = _context(actor, "failed-operation")
    repo = SQLAlchemyAgentRunRepository(session_factory=ledger_sessions)
    run = AgentRun(user_id=str(actor.user_id), message="检查未完成的任务", status="failed")
    run.metadata.update(
        runtime_context=context, task_context={"task_id": run.run_id, "root_run_id": run.run_id}
    )
    historical = AgentRun(user_id=run.user_id, message="未经授权的历史任务", status="failed")
    historical.metadata.update(
        runtime_context=context,
        task_context={"task_id": historical.run_id, "root_run_id": historical.run_id},
    )
    repo.save(historical)
    original = repo.save(run)

    def outage(*args, **kwargs):
        raise TimeoutError("temporary test store outage")

    with monkeypatch.context() as unavailable_store:
        if unavailable == "memory":
            unavailable_store.setattr(service, "propose_memory_candidate", outage)
        elif unavailable == "authority":
            from sqlalchemy.exc import OperationalError

            def failed_authority_read(*args, **kwargs):
                raise OperationalError("read actor", {}, ConnectionError("host database offline"))

            unavailable_store.setattr(
                "app.infrastructure.auth.agent_mod_scope._bound_actor", failed_authority_read
            )
        elif unavailable in {
            "legacy_conversation",
            "delivery_before_write",
            "delivery_after_write",
        }:
            from app.application.agent_runtime import pipeline

            capture = pipeline.record_run_outcome

            def unconfirmed_delivery(**kwargs):
                if unavailable == "delivery_before_write":
                    outage()
                ack = capture(**kwargs)
                if unavailable == "delivery_after_write":
                    outage()
                # Older receipts could separately acknowledge the memory.
                return {**ack, "conversation_status": "unavailable"}

            unavailable_store.setattr(pipeline, "record_run_outcome", unconfirmed_delivery)
        else:
            unavailable_store.setattr(ConversationService, "save_turn", outage)
        RunKnowledge(repo).remember_run_outcome_for(original)
    repo.save(original)
    receipt = repo.get(run.run_id).metadata["memory_feedback"]
    if unavailable == "authority":
        assert receipt["memory_status"] == "unavailable"
        assert receipt["reason"] == "memory_authority_unavailable"
        assert not service.list_memories(scoped_personal_memory_id(context))
        _assert_host_messages(actor, "failed-operation", 0)
    elif unavailable in {"delivery_before_write", "delivery_after_write"}:
        assert (receipt["memory_status"], receipt["conversation_status"]) == (
            "unavailable",
            "unavailable",
        )
        assert receipt["reason"] == "terminal_delivery_unconfirmed"
    elif unavailable == "legacy_conversation":
        with monkeypatch.context() as unavailable_store:
            unavailable_store.setattr(ConversationService, "save_turn", outage)
            reconcile_unavailable_terminal_memory(repository=repo, cursor={}, stopped=lambda: False)
        deferred = repo.get(run.run_id).metadata["memory_feedback"]
        assert deferred["conversation_status"] == "unavailable"
        assert deferred["memory_status"] == "pending"
        assert deferred["memory_id"] == receipt["memory_id"]
    else:
        assert receipt[f"{unavailable}_status"] == "unavailable"
    if after_restart == "revoked":
        with actor.factory.begin() as db:
            db.delete(db.get(Session, actor.session_row_id))
    elif after_restart == "capture_disabled":
        monkeypatch.setenv("XCAGI_MEMORY_CAPTURE", "0")
    elif after_restart == "hooks_disabled":
        monkeypatch.setenv("XCAGI_AGENT_RUNTIME_HOOKS", "0")

    restarted = SQLAlchemyAgentRunRepository(session_factory=ledger_sessions)
    service = _open_memory_stores(monkeypatch, tmp_path)

    def must_not_rerun(*args, **kwargs):
        pytest.fail("delivery recovery ran business or learning")

    monkeypatch.setattr(RunKnowledge, "remember_run_outcome_for", must_not_rerun)
    monkeypatch.setattr(
        "app.application.agent_orchestrator.plan_selection_feedback.propose_selection_learning",
        must_not_rerun,
    )
    dispatcher = AgentTaskDispatcher(
        run_repository=restarted,
        execution_repository=SQLAlchemyTaskExecutionRepository(session_factory=ledger_sessions),
    )
    recover_outcome = dispatcher._recover_outcome

    def memory_observer(kind, *args):
        # Use the production observer and cursor; independent workers own other domains.
        if kind == "terminal_memory":
            recover_outcome(kind, *args)

    monkeypatch.setattr(dispatcher, "_recover_outcome", memory_observer)
    dispatcher._recover_outcomes()
    observer = dispatcher._outcome_workers["terminal_memory"]
    observer.thread.join(timeout=5)
    assert observer.outcome == "ok"
    # Even re-enabling capture later must not resurrect a delivery stopped by opt-out.
    monkeypatch.setenv("XCAGI_AGENT_RUNTIME_HOOKS", "1")
    monkeypatch.setenv("XCAGI_MEMORY_CAPTURE", "1")
    assert (
        reconcile_unavailable_terminal_memory(
            repository=restarted, cursor={}, stopped=lambda: False
        )
        == 0
    )
    final = restarted.get(run.run_id).metadata["memory_feedback"]
    assert final["feedback_id"] == receipt["feedback_id"]
    memories = service.list_memories(scoped_personal_memory_id(context))
    if after_restart == "retry":
        assert len(memories) == 1 and memories[0]["memory_id"] == final["memory_id"]
        assert (final["memory_status"], final["conversation_status"]) == ("pending", "written")
    else:
        assert not memories and final["memory_status"] == "skipped"
    expected_count = (
        0
        if unavailable in {"authority", "delivery_before_write"} and after_restart == "revoked"
        else 2
    )
    _assert_host_messages(actor, "failed-operation", expected_count)
    assert "memory_feedback" not in restarted.get(historical.run_id).metadata


@pytest.mark.parametrize("outage", [None, "memory", "conversation"])
@pytest.mark.parametrize("withdraw", [False, True], ids=["current-revision", "withdrawn-turn"])
def test_terminal_memory_honors_conversation_revision(
    monkeypatch, tmp_path, trusted_actor, outage, withdraw
):
    from app.application.ai_chat.dialogue_memory import bind_chat_turn_context
    from app.application.task_conversation_store import TaskConversationStore

    actor = trusted_actor()
    monkeypatch.setenv("XCAGI_AGENT_RUNTIME_HOOKS", "1")
    monkeypatch.setenv("XCAGI_MEMORY_CAPTURE", "1")
    monkeypatch.setenv("XCAGI_USER_MEMORY_JSON_PATH", str(tmp_path / "authority.json"))
    monkeypatch.setenv("XCAGI_LONG_TERM_MEMORY_BACKEND", "legacy")
    service = _open_memory_stores(monkeypatch, tmp_path)
    repo = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
    session_id = "withdrawn-turn"
    context = _context(actor, session_id)
    message = "Original operation"
    bind_chat_turn_context(message, context)
    message_id = ConversationService().save_message(
        session_id,
        str(actor.user_id),
        "user",
        message,
        expected_revision=context["_conversation_revision"],
    )
    run = AgentRun(user_id=str(actor.user_id), message=message, status="failed")
    run.metadata.update(
        runtime_context=context,
        task_context={"task_id": run.run_id, "root_run_id": run.run_id},
    )
    saved = repo.save(run)
    assert saved.metadata["runtime_context"]["_conversation_revision"] == 0
    if outage:

        def offline(*args, **kwargs):
            raise TimeoutError("memory storage temporarily offline")

        with monkeypatch.context() as unavailable:
            if outage == "memory":
                unavailable.setattr(service, "propose_memory_candidate", offline)
            else:
                unavailable.setattr(ConversationService, "save_turn", offline)
            RunKnowledge(repo).remember_run_outcome_for(saved)
        repo.save(saved)
        original = saved.metadata["memory_feedback"]
        assert original["conversation_status"] == (
            "written" if outage == "memory" else "unavailable"
        )
        assert original["memory_status"] == "unavailable"
        assert service.list_memories(scoped_personal_memory_id(context)) == []
    history = TaskConversationStore()
    if withdraw:
        assert (
            history.delete_messages_from(
                session_id=session_id,
                user_id=actor.user_id,
                message_id=message_id,
                expected_revision=context["_conversation_revision"],
            )
            >= 1
        )
    if outage:
        restarted = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
        assert (
            reconcile_unavailable_terminal_memory(
                repository=restarted, cursor={}, stopped=lambda: False
            )
            == 1
        )
        saved = restarted.get(run.run_id)
        assert saved.metadata["memory_feedback"]["feedback_id"] == original["feedback_id"]
        assert (
            reconcile_unavailable_terminal_memory(
                repository=restarted, cursor={}, stopped=lambda: False
            )
            == 0
        )
    else:
        RunKnowledge(repo).remember_run_outcome_for(saved)
    receipt = saved.metadata["memory_feedback"]
    if not withdraw:
        assert (receipt["conversation_status"], receipt["memory_status"]) == ("written", "pending")
        assert len(service.list_memories(scoped_personal_memory_id(context))) == 1
        _assert_host_messages(actor, session_id, 3)
        return
    assert receipt["conversation_status"] == "denied"
    assert receipt["reason"] == "conversation_binding_denied"
    assert service.list_memories(scoped_personal_memory_id(context)) == []
    assert history.memory_snapshot(
        session_id=session_id, user_id=actor.user_id, include_messages=True
    ) == {"revision": 1, "messages": []}


@pytest.mark.parametrize(
    "revision,accepted",
    [
        ({}, False),
        ({"_conversation_revision": None}, False),
        ({"_conversation_revision": True}, False),
        ({"_conversation_revision": 1}, True),
    ],
    ids=["legacy", "explicit-null", "bool", "current-nonzero"],
)
def test_edited_transcript_requires_a_matching_typed_revision(
    monkeypatch, tmp_path, trusted_actor, revision, accepted
):
    from app.application.agent_runtime.pipeline import record_run_outcome
    from app.application.task_conversation_store import TaskConversationStore

    actor = trusted_actor()
    monkeypatch.setenv("XCAGI_MEMORY_CAPTURE", "1")
    monkeypatch.setenv("XCAGI_USER_MEMORY_JSON_PATH", str(tmp_path / "authority.json"))
    monkeypatch.setenv("XCAGI_LONG_TERM_MEMORY_BACKEND", "legacy")
    authority = _open_memory_stores(monkeypatch, tmp_path)
    session_id = "edited-conversation"
    owner = str(actor.user_id)
    context = {**_context(actor, session_id), **revision}
    initial = ConversationService().save_message(session_id, owner, "user", "first")
    history = TaskConversationStore()
    assert (
        history.delete_messages_from(
            session_id=session_id, user_id=actor.user_id, message_id=initial
        )
        == 1
    )
    receipt = record_run_outcome(
        user_id=owner,
        task="task",
        summary="result",
        success=False,
        session_id=session_id,
        metadata={"run_id": "run-1", "feedback_id": "result-1"},
        context=context,
    )
    snapshot = history.memory_snapshot(
        session_id=session_id, user_id=actor.user_id, include_messages=True
    )
    assert snapshot["revision"] == 1
    assert len(snapshot["messages"]) == (2 if accepted else 0)
    assert receipt["conversation_status"] == ("written" if accepted else "denied")
    assert len(authority.list_memories(scoped_personal_memory_id(context))) == int(accepted)
