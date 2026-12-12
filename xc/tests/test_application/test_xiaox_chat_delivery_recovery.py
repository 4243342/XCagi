"""Recover the original queued response without rewriting damaged task evidence."""

import json

import pytest

from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_http_runtime import runtime_entry as runtime_entry
from tests.test_application.test_xiaox_chat_delivery import (
    assert_only_delivery_changed,
    delivery_offline,
    delivery_receipt,
    queue_chat,
)


@pytest.mark.parametrize(
    "damage", ["runtime_context", "runtime_requests", "receipt", "_xiaox_queued_request"]
)
def test_recent_damaged_turn_does_not_block_original_reply(runtime_entry, monkeypatch, damage):
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.ai_chat.queued_chat_delivery import reconcile_pending_chat_replies
    from app.db.models import AIConversation
    from app.db.models.agent import AgentRunRecord
    from app.domain.shared_services.conversation_service import ConversationService

    state = runtime_entry
    context, queued, ack = queue_chat(state, monkeypatch)
    with monkeypatch.context() as offline:
        offline.setattr(ConversationService, "settle_queued_reply", delivery_offline)
        run = state.drain(queued["run_id"])
    with state.actor.factory.begin() as db:
        original = db.get(AgentRunRecord, run.run_id)
        payload = json.loads(original.payload_json)
        payload["run_id"] = "damaged-run"
        metadata = payload["metadata"]
        if damage == "receipt":
            metadata["runtime_requests"] = {"broken": ["bad"]}
        else:
            metadata[damage] = ["bad"]
        damaged = json.dumps(payload)
        db.add(
            AgentRunRecord(
                run_id="damaged-run",
                user_id=original.user_id,
                intent=original.intent,
                status=original.status,
                message=original.message,
                payload_json=damaged,
                created_at=original.created_at,
                updated_at="9999-01-01T00:00:00",
            )
        )
    # The same malformed row heads every recent page, even after a restart.
    cursor = {}
    # Delivery updates the original row once, so the sweep sees its new version too.
    for expected, last_id in ((1, run.run_id), (0, run.run_id), (0, "damaged-run"), (0, None)):
        restored = SQLAlchemyAgentRunRepository(session_factory=state.actor.factory)
        assert (
            reconcile_pending_chat_replies(repository=restored, cursor=cursor, limit=1) == expected
        )
        assert cursor.get("run_id") == last_id
    assert cursor == {}
    with state.actor.factory() as db:
        assert db.get(AgentRunRecord, "damaged-run").payload_json == damaged
        rows = db.query(AIConversation).order_by(AIConversation.id).all()
        assert [row.id for row in rows] == ack["message_ids"]
        assert rows[1].content == run.final_output["xiaox_result"]["output"]
    delivered = restored.get(run.run_id)
    assert_only_delivery_changed(delivered, run)
    assert delivery_receipt(delivered, context["turn_id"])["state"] == "delivered"
    assert state.queue.get(run.run_id).execution_count == len(state.calls) == 1


@pytest.mark.parametrize(
    "damage", ["runtime_context", "runtime_requests", "receipt", "_xiaox_queued_request"]
)
def test_history_keeps_damaged_original_until_repaired(runtime_entry, monkeypatch, damage):
    from app.application.task_conversation_store import TaskConversationStore
    from app.db.models.agent import AgentRunRecord
    from app.domain.shared_services.conversation_service import ConversationService
    from app.infrastructure.tenant_scope import tenant_scope

    state = runtime_entry
    context, queued, ack = queue_chat(state, monkeypatch)
    with monkeypatch.context() as offline:
        offline.setattr(ConversationService, "settle_queued_reply", delivery_offline)
        run = state.drain(queued["run_id"])
    with state.actor.factory.begin() as db:
        row = db.get(AgentRunRecord, run.run_id)
        original = row.payload_json
        payload = json.loads(original)
        metadata = payload["metadata"]
        if damage == "receipt":
            metadata["runtime_requests"][metadata["_xiaox_queued_request"]["request_key"]] = ["bad"]
        else:
            metadata[damage] = ["bad"]
        damaged = row.payload_json = json.dumps(payload)

    def read():
        with tenant_scope(state.actor.tenant_id):
            page = TaskConversationStore().get_history(
                session_id=context["conversation_id"],
                user_id=state.actor.user_id,
                mod_id=context.get("mod_id", ""),
                turn_id=context["turn_id"],
            )
        assert [r["id"] for r in page["messages"]] == ack["message_ids"]
        return page["messages"][1]["content"]

    assert read() == queued["output"]
    with state.actor.factory.begin() as db:
        row = db.get(AgentRunRecord, run.run_id)
        assert row.payload_json == damaged
        row.payload_json = original
    assert read() == run.final_output["xiaox_result"]["output"]
    assert state.queue.get(run.run_id).execution_count == len(state.calls) == 1
