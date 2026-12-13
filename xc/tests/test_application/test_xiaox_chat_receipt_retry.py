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
