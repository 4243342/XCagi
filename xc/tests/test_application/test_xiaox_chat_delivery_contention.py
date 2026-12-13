"""A busy conversation must not stall the dispatcher's other replies."""

from concurrent.futures import ThreadPoolExecutor

import pytest

from app.application.ai_chat.queued_chat_delivery import reconcile_pending_chat_replies
from app.db.models import AIConversation, AIConversationSession
from app.db.models.agent import AgentRunRecord
from app.domain.shared_services.conversation_service import ConversationService
from tests.fixtures.backend_ci_isolation import trusted_actors_on_engine
from tests.fixtures.task_admission import admission_sessions as admission_sessions
from tests.fixtures.xiaox_http_runtime import runtime_entry as runtime_entry
from tests.test_application.test_xiaox_chat_delivery import (
    delivery_offline,
    delivery_receipt,
    queue_chat,
)


@pytest.fixture
def trusted_actor(admission_sessions, monkeypatch):
    yield from trusted_actors_on_engine(admission_sessions.kw["bind"], monkeypatch)


@pytest.mark.parametrize("target", ["run", "session"])
def test_busy_reply_is_deferred_without_replaying(runtime_entry, monkeypatch, target):
    state = runtime_entry
    factory = state.actor.factory
    postgres = factory.kw["bind"].dialect.name == "postgresql"
    turns = []
    with monkeypatch.context() as offline:
        offline.setattr(ConversationService, "settle_queued_reply", delivery_offline)
        for name in ("ready", "busy"):
            context, queued, ack = queue_chat(state, monkeypatch, name)
            run = state.drain(queued["run_id"])
            turns.append((run.run_id, context["turn_id"], ack["message_ids"]))

    def scan():
        return reconcile_pending_chat_replies(repository=state.repository)

    with ThreadPoolExecutor(max_workers=1) as pool, factory.begin() as db:
        if not postgres:
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        if target == "run":
            db.query(AgentRunRecord).filter_by(run_id=turns[-1][0]).with_for_update().one()
        else:
            db.query(AIConversationSession).filter_by(
                public_session_id="busy"
            ).with_for_update().one()
        assert pool.submit(scan).result(timeout=2) == int(postgres)
        assert (
            delivery_receipt(state.repository.get(turns[-1][0]), turns[-1][1])["state"] == "failed"
        )
    assert scan() == (1 if postgres else 2)
    assert scan() == 0
    with factory() as db:
        assert db.query(AIConversation).count() == 4
        for run_id, turn, ids in turns:
            delivered = state.repository.get(run_id)
            assert delivery_receipt(delivered, turn)["state"] == "delivered"
            assert (
                db.get(AIConversation, ids[-1]).content
                == delivered.final_output["xiaox_result"]["output"]
            )
            assert state.queue.get(run_id).execution_count == 1
    assert len(state.calls) == 2


def test_busy_receipt_after_commit_recovers_original_message(runtime_entry, monkeypatch):
    from app.application.ai_chat import queued_chat_delivery as delivery

    state = runtime_entry
    factory = state.actor.factory
    context, queued, ack = queue_chat(state, monkeypatch)
    with monkeypatch.context() as offline:
        offline.setattr(ConversationService, "settle_queued_reply", delivery_offline)
        run = state.drain(queued["run_id"])

    original = delivery.record_queued_chat_delivery
    with ThreadPoolExecutor(max_workers=1) as pool, factory.begin() as db:

        def busy_receipt(*args, **kwargs):
            if db.get_bind().dialect.name == "sqlite":
                db.connection().exec_driver_sql("BEGIN IMMEDIATE")
            db.query(AgentRunRecord).filter_by(run_id=run.run_id).with_for_update().one()
            original(*args, **kwargs)

        with monkeypatch.context() as busy:
            busy.setattr(delivery, "record_queued_chat_delivery", busy_receipt)
            assert (
                pool.submit(reconcile_pending_chat_replies, repository=state.repository).result(
                    timeout=2
                )
                == 1
            )
        assert (
            db.get(AIConversation, ack["message_ids"][-1]).content
            == run.final_output["xiaox_result"]["output"]
        )
        assert (
            delivery_receipt(state.repository.get(run.run_id), context["turn_id"])["state"]
            == "failed"
        )

    assert reconcile_pending_chat_replies(repository=state.repository) == 0
    receipt = delivery_receipt(state.repository.get(run.run_id), context["turn_id"])
    assert receipt["state"] == "delivered"
    assert receipt["message_ids"] == ack["message_ids"][-1:]
    assert len(state.calls) == 1


@pytest.mark.parametrize("timeout", [10, 5000])
def test_reply_lock_budget_preserves_connection_settings(admission_sessions, timeout):
    from app.application.ai_chat.chat_recovery_write import ReplySweep, begin_reply_write

    with admission_sessions() as db:
        connection = db.connection()
        sql = connection.exec_driver_sql
        if connection.dialect.name == "sqlite":
            previous = sql("PRAGMA busy_timeout").scalar_one()
            try:
                sql(f"PRAGMA busy_timeout={timeout}")
                begin_reply_write(db, sweep=ReplySweep())
                assert sql("PRAGMA busy_timeout").scalar_one() == timeout
            finally:
                sql(f"PRAGMA busy_timeout={previous}")
        else:
            setting = "SELECT setting FROM pg_settings WHERE name = 'lock_timeout'"
            previous = sql(setting).scalar_one()
            sql(f"SET LOCAL lock_timeout = '{timeout}ms'")
            begin_reply_write(db, sweep=ReplySweep())
            assert int(sql(setting).scalar_one()) == min(timeout, 50)
            db.rollback()
            assert db.connection().exec_driver_sql(setting).scalar_one() == previous
