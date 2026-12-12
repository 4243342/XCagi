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


@pytest.mark.parametrize("action", ["cancel", "pause"])
@pytest.mark.parametrize("started", [False, True])
@pytest.mark.parametrize("uncertain", [False, True])
def test_control_before_chat_delivery(runtime_entry, monkeypatch, action, started, uncertain):
    from app.application.task_conversation_store import TaskConversationStore
    from app.db.models import AIConversation
    from app.domain.shared_services.conversation_service import ConversationService
    from app.infrastructure.tenant_scope import tenant_scope
    from tests.test_application.test_xiaox_chat_delivery import runtime_waiting

    state = runtime_entry
    context, queued, ack = queue_chat(state, monkeypatch)
    run_id = queued["run_id"]
    if started:
        runtime_waiting(state, monkeypatch, "waiting_user")
        with monkeypatch.context() as offline:
            offline.setattr(ConversationService, "settle_queued_reply", delivery_offline)
            state.drain(run_id)
    if uncertain:
        run = state.repository.get(run_id)
        run.metadata["recovery"] = {"state": "manual_reconciliation_required"}
        state.repository.save(run)
    response = state.client.post(f"/api/agent/runs/{run_id}/{action}")
    assert response.status_code == 200, response.text
    controlled = state.repository.get(run_id)
    with state.actor.factory() as db:
        row = db.get(AIConversation, ack["message_ids"][1])
        original = row.content, row.conversation_metadata
    for _ in range(2):
        with tenant_scope(state.actor.tenant_id):
            page = TaskConversationStore().get_history(
                session_id=context["conversation_id"],
                user_id=state.actor.user_id,
                mod_id=context.get("mod_id", ""),
                turn_id=context["turn_id"],
            )
        message = page["messages"][1]
        expected = "unknown" if uncertain else controlled.status
        metadata = json.loads(message["metadata"])
        assert metadata["summary"]["status"] == expected
        assert metadata["ui"]["workflowAction"] == expected
        assert metadata["ui"]["runtimeContinuation"]["runId"] is None
        receipt = page["turn_receipt" if action == "cancel" or uncertain else "active_turn"]
        assert receipt["status"] == expected
        assert receipt["requires_reconciliation"] is uncertain
        if uncertain:
            assert "请勿重复提交" in message["content"] and "已有调用" not in message["content"]
        assert receipt["retryable"] is False
        assert receipt["message"] == message["content"] != original[0]
    with state.actor.factory() as db:
        row = db.get(AIConversation, ack["message_ids"][1])
        assert (row.content, row.conversation_metadata) == original
    assert state.repository.get(run_id).to_dict() == controlled.to_dict()
    assert len(state.calls) == int(started)


@pytest.mark.parametrize("mismatch", ["current", "result", "pending"])
def test_control_of_another_request_cannot_replace_history(runtime_entry, monkeypatch, mismatch):
    from app.application.task_conversation_store import TaskConversationStore
    from app.db.models.agent import AgentRunRecord
    from app.infrastructure.tenant_scope import tenant_scope

    state = runtime_entry
    context, queued, _ = queue_chat(state, monkeypatch)
    run_id = queued["run_id"]
    assert state.client.post(f"/api/agent/runs/{run_id}/cancel").status_code == 200
    with state.actor.factory.begin() as db:
        row = db.get(AgentRunRecord, run_id)
        payload = json.loads(row.payload_json)
        metadata = payload["metadata"]
        key = metadata["runtime_current_request_key"]
        if mismatch == "current":
            metadata["runtime_current_request_key"] = "later"
        elif mismatch == "pending":
            metadata["_xiaox_queued_request"]["request_key"] = "later"
        else:
            metadata["runtime_requests"][key]["result"]["run_id"] = "other"
        row.payload_json = json.dumps(payload)
    with tenant_scope(state.actor.tenant_id):
        page = TaskConversationStore().get_history(
            session_id=context["conversation_id"],
            user_id=state.actor.user_id,
            mod_id=context.get("mod_id", ""),
        )
    assert json.loads(page["messages"][1]["metadata"])["summary"]["status"] == "queued"
    assert not state.calls


def test_paused_queue_history_allows_delivery_after_resume(runtime_entry, monkeypatch):
    from app.application.task_conversation_store import TaskConversationStore
    from app.infrastructure.tenant_scope import tenant_scope

    state = runtime_entry
    context, queued, ack = queue_chat(state, monkeypatch)
    run_id = queued["run_id"]

    def read():
        with tenant_scope(state.actor.tenant_id):
            page = TaskConversationStore().get_history(
                session_id=context["conversation_id"],
                user_id=state.actor.user_id,
                mod_id=context.get("mod_id", ""),
                turn_id=context["turn_id"],
            )
        assert [row["id"] for row in page["messages"]] == ack["message_ids"]
        return json.loads(page["messages"][1]["metadata"])["summary"]["status"]

    assert state.client.post(f"/api/agent/runs/{run_id}/pause").status_code == 200
    assert read() == "paused"
    response = state.client.post(
        f"/api/agent/runs/{run_id}/resume", json={"request_id": "resume-before-delivery"}
    )
    assert response.status_code == 202, response.text
    assert read() == "queued"
    assert state.drain(run_id).status == "completed"
    assert read() == "completed"
    assert len(state.calls) == 1
