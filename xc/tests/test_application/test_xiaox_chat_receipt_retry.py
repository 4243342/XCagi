"""Bounded SQLite retries for a committed message with no delivery receipt."""

import pytest
from sqlalchemy.exc import OperationalError

from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_http_runtime import runtime_entry as runtime_entry
from tests.test_application.test_xiaox_chat_delivery import (
    assert_only_delivery_changed,
    delivery_offline,
    delivery_receipt,
    queue_chat,
    runtime_waiting,
)


@pytest.mark.parametrize("status", ["waiting_user", "paused"])
def test_reply_receipt_rechecks_short_sqlite_contention(runtime_entry, monkeypatch, status):
    from app.application.ai_chat import queued_chat_delivery as delivery
    from app.db.models import AIConversation
    from app.domain.shared_services.conversation_service import ConversationService

    state = runtime_entry
    context, queued, ack = queue_chat(state, monkeypatch)
    runtime_waiting(state, monkeypatch, status)
    with monkeypatch.context() as offline:
        offline.setattr(ConversationService, "settle_queued_reply", delivery_offline)
        run = state.drain(queued["run_id"])
    assert run.status == status
    begin = delivery.begin_reply_write
    attempts = []

    def release_after_first_wait(db, *, sweep):
        attempts.append(sweep)
        if len(attempts) == 1:
            # Hold a real competing writer only during the first ledger acquisition.
            with state.actor.factory() as other:
                other.connection().exec_driver_sql("BEGIN IMMEDIATE")
                assert other.get(AIConversation, ack["message_ids"][-1]).content != queued["output"]
                begin(db, sweep=sweep)
        else:
            begin(db, sweep=sweep)

    monkeypatch.setattr(delivery, "begin_reply_write", release_after_first_wait)
    assert delivery.reconcile_pending_chat_replies(repository=state.repository) == 1
    restored = state.repository.get(run.run_id)
    receipt = delivery_receipt(restored, context["turn_id"])
    assert receipt["state"] == "delivered"
    assert receipt["message_ids"] == ack["message_ids"][-1:]
    assert len(attempts) == 2 and attempts[0] is attempts[1]
    assert_only_delivery_changed(restored, run)
    assert delivery.reconcile_pending_chat_replies(repository=state.repository) == 0
    assert state.queue.get(run.run_id).execution_count == len(state.calls) == 1


@pytest.mark.parametrize("fault", ["exhausted", "disconnected", "other_error", "write"])
def test_reply_receipt_defers_unsafe_retries(runtime_entry, monkeypatch, fault):
    import sqlite3

    from app.application.ai_chat import queued_chat_delivery as delivery
    from app.domain.shared_services.conversation_service import ConversationService

    state = runtime_entry
    context, queued, ack = queue_chat(state, monkeypatch)
    with monkeypatch.context() as offline:
        offline.setattr(ConversationService, "settle_queued_reply", delivery_offline)
        run = state.drain(queued["run_id"])
    attempts = []

    def unavailable(*args, **kwargs):
        attempts.append(True)
        if fault == "exhausted":
            kwargs["sweep"].sqlite_wait_seconds = 0
        reason = "database is locked" if fault != "other_error" else "disk I/O error"
        raise OperationalError(
            "delivery",
            {},
            sqlite3.OperationalError(reason),
            connection_invalidated=fault == "disconnected",
        )

    with monkeypatch.context() as busy:
        if fault == "write":
            busy.setattr(type(state.repository), "save_if_unchanged_in_session", unavailable)
        else:
            busy.setattr(delivery, "begin_reply_write", unavailable)
        assert delivery.reconcile_pending_chat_replies(repository=state.repository) == 1
    assert len(attempts) == 1
    assert delivery.queued_delivery_status(state.repository.get(run.run_id)) == "failed"
    assert delivery.reconcile_pending_chat_replies(repository=state.repository) == 0
    current = state.repository.get(run.run_id)
    assert delivery_receipt(current, context["turn_id"])["message_ids"] == ack["message_ids"][-1:]
    assert state.queue.get(run.run_id).execution_count == len(state.calls) == 1


@pytest.mark.parametrize("status", ["completed", "waiting_user", "paused"])
def test_sweep_skips_writer_for_exact_delivered_turn(runtime_entry, monkeypatch, status):
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.ai_chat import chat_recovery_write, queued_chat_delivery

    state = runtime_entry
    context, queued, ack = queue_chat(state, monkeypatch)
    if status != "completed":
        runtime_waiting(state, monkeypatch, status)
    run = state.drain(queued["run_id"])
    saved = delivery_receipt(run, context["turn_id"])
    assert saved["state"] == "delivered"
    assert saved["message_ids"] == ack["message_ids"][-1:]
    assert type(saved["message_ids"][0]) is int
    assert type(saved["scope"]["conversation_revision"]) is int
    restored = SQLAlchemyAgentRunRepository(session_factory=state.actor.factory)
    writes = []
    begin = chat_recovery_write.begin_reply_write

    def observe(db, *, sweep):
        writes.append(sweep)
        return begin(db, sweep=sweep)

    monkeypatch.setattr(chat_recovery_write, "begin_reply_write", observe)
    monkeypatch.setattr(queued_chat_delivery, "begin_reply_write", observe)
    cursor = {}
    for _ in range(2):
        assert (
            queued_chat_delivery.reconcile_pending_chat_replies(
                repository=restored, cursor=cursor, limit=1
            )
            == 0
        )
    assert writes == []
    assert restored.get(run.run_id).to_dict() == run.to_dict()
    assert state.queue.get(run.run_id).execution_count == len(state.calls) == 1


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("run_id", "old-run"),
        ("turn_id", "old-turn"),
        ("scope", {}),
        ("revision", False),
        ("revision", 0.0),
        ("float_id", None),
        ("duplicate_id", None),
        ("message_ids", [2**63]),
        ("result_digest", "old-result"),
        ("message_ids", [False]),
        ("message_ids", []),
        ("state", "failed"),
    ],
)
def test_sweep_still_repairs_incomplete_or_stale_delivery(runtime_entry, monkeypatch, field, value):
    import json

    from app.application.ai_chat.queued_chat_delivery import (
        queued_delivery_status,
        reconcile_pending_chat_replies,
    )
    from app.db.models import AIConversation
    from app.db.models.agent import AgentRunRecord
    from app.domain.shared_services.conversation_service import ConversationService

    state = runtime_entry
    context, queued, ack = queue_chat(state, monkeypatch)
    with monkeypatch.context() as offline:
        offline.setattr(ConversationService, "settle_queued_reply", delivery_offline)
        run = state.drain(queued["run_id"])
    with state.actor.factory.begin() as db:
        row = db.get(AgentRunRecord, run.run_id)
        data = json.loads(row.payload_json)
        key = data["metadata"]["_xiaox_queued_request"]["request_key"]
        prior = data["metadata"]["delivery_receipts"][key]
        prior.update(state="delivered", message_ids=ack["message_ids"][-1:])
        if field == "revision":
            prior["scope"]["conversation_revision"] = value
        elif field == "float_id":
            prior["message_ids"] = [float(ack["message_ids"][-1])]
        elif field == "duplicate_id":
            prior["message_ids"] *= 2
        else:
            prior[field] = value
        row.payload_json = json.dumps(data)
    damaged = state.repository.get(run.run_id)
    assert queued_delivery_status(damaged) != "delivered"
    assert reconcile_pending_chat_replies(repository=state.repository) == 1
    assert reconcile_pending_chat_replies(repository=state.repository) == 0
    current = state.repository.get(run.run_id)
    assert queued_delivery_status(current) == "delivered"
    saved = delivery_receipt(current, context["turn_id"])
    assert saved["state"] == "delivered"
    assert saved["message_ids"] == ack["message_ids"][-1:]
    assert type(saved["message_ids"][0]) is int
    assert type(saved["scope"]["conversation_revision"]) is int
    with state.actor.factory() as db:
        rows = db.query(AIConversation).order_by(AIConversation.id).all()
        assert [r.id for r in rows] == ack["message_ids"]
        assert rows[-1].content == run.final_output["xiaox_result"]["output"]
    assert state.queue.get(run.run_id).execution_count == len(state.calls) == 1
