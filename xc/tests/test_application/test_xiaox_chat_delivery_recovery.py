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

BAD_RESULTS = {
    "business_receipts": 1,
    "tool_calls": 2,
    "ok": "false",
    "execution_state": ["completed"],
    "output": {"text": "unverified"},
    "mismatch": "另一个版本的回报",
    "invalid_text": "\ud800",
    "invalid_number": float("inf"),
}
DAMAGE_CASES = [
    "runtime_context",
    "runtime_requests",
    "receipt",
    "_xiaox_queued_request",
    *BAD_RESULTS,
]


def damage_result(payload, damage):
    metadata = payload["metadata"]
    key = metadata["_xiaox_queued_request"]["request_key"]
    result = metadata["runtime_requests"][key]["result"]
    final = payload["final_output"]["xiaox_result"]
    result["run_id"] = final["run_id"] = payload["run_id"]
    if damage == "invalid_text":
        result["output"] = final["output"] = BAD_RESULTS[damage]
    elif damage == "invalid_number":
        result["active_seconds"] = final["active_seconds"] = BAD_RESULTS[damage]
    elif damage == "mismatch":
        result["output"] = BAD_RESULTS[damage]
    else:
        result[damage] = final[damage] = BAD_RESULTS[damage]


@pytest.mark.parametrize(
    "damage",
    [*DAMAGE_CASES, "turn_encoding", "owner_digits", "tenant_digits", "approval_decision"],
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
        if damage in BAD_RESULTS:
            damage_result(payload, damage)
        elif damage == "turn_encoding":
            metadata["runtime_requests"] = {
                "original": {"turn_id": "\ud800", "state": "returned", "result": {}}
            }
        elif damage == "owner_digits":
            metadata["runtime_context"]["local_user_id"] = "²"
        elif damage == "tenant_digits":
            metadata["runtime_context"]["tenant_id"] = "9" * 5000
        elif damage == "approval_decision":
            metadata["approval_decision"] = {"decision": []}
        elif damage == "receipt":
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


@pytest.mark.parametrize("damage", DAMAGE_CASES)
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
        if damage in BAD_RESULTS:
            damage_result(payload, damage)
        elif damage == "receipt":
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
        return page

    page = read()
    if damage in BAD_RESULTS:
        receipt = page["turn_receipt"]
        assert receipt["status"] == "unknown"
        assert receipt["requires_reconciliation"] and not receipt["retryable"]
        assert "请勿重复提交" in page["messages"][1]["content"] == receipt["message"]
        with state.actor.factory() as db:
            from app.db.models import AIConversation

            assert db.get(AIConversation, ack["message_ids"][1]).content == queued["output"]
    else:
        assert page["messages"][1]["content"] == queued["output"]
    with state.actor.factory.begin() as db:
        row = db.get(AgentRunRecord, run.run_id)
        assert row.payload_json == damaged
        row.payload_json = original
    assert read()["messages"][1]["content"] == run.final_output["xiaox_result"]["output"]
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


@pytest.mark.parametrize("damage", ["business_receipts", "delivery_state"])
def test_damaged_evidence_after_delivery_preserves_original_chat(
    runtime_entry, monkeypatch, damage
):
    from app.application.ai_chat.queued_chat_delivery import queued_delivery_status
    from app.application.task_conversation_store import TaskConversationStore
    from app.db.models.agent import AgentRunRecord
    from app.infrastructure.tenant_scope import tenant_scope

    state = runtime_entry
    context, queued, ack = queue_chat(state, monkeypatch)
    run = state.drain(queued["run_id"])
    assert queued_delivery_status(run) == "delivered"
    with state.actor.factory.begin() as db:
        row = db.get(AgentRunRecord, run.run_id)
        payload = json.loads(row.payload_json)
        metadata = payload["metadata"]
        key = metadata["_xiaox_queued_request"]["request_key"]
        if damage == "business_receipts":
            damage_result(payload, damage)
        else:
            metadata["delivery_receipts"][key]["state"] = ["delivered"]
        damaged = row.payload_json = json.dumps(payload)
    assert queued_delivery_status(state.repository.get(run.run_id)) == "pending"
    if damage == "business_receipts":
        with tenant_scope(state.actor.tenant_id):
            page = TaskConversationStore().get_history(
                session_id=context["conversation_id"],
                user_id=state.actor.user_id,
                mod_id=context.get("mod_id", ""),
                turn_id=context["turn_id"],
            )
        assert [r["id"] for r in page["messages"]] == ack["message_ids"]
        assert page["messages"][1]["content"] == run.final_output["xiaox_result"]["output"]
    with state.actor.factory() as db:
        assert db.get(AgentRunRecord, run.run_id).payload_json == damaged
    assert state.queue.get(run.run_id).execution_count == len(state.calls) == 1


def test_bad_earlier_result_does_not_hide_current_turn_on_same_run(runtime_entry, monkeypatch):
    from app.application.ai_chat.queued_chat_delivery import reconcile_pending_chat_replies
    from app.db.models import AIConversation
    from app.db.models.agent import AgentRunRecord
    from app.domain.shared_services.conversation_service import ConversationService
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest

    state = runtime_entry
    context, queued, ack = queue_chat(state, monkeypatch)
    with monkeypatch.context() as offline:
        offline.setattr(ConversationService, "settle_queued_reply", delivery_offline)
        run = state.drain(queued["run_id"])
    turn = "earlier"
    key = canonical_digest({"turn_id": turn, "owner": run.user_id})
    earlier = {
        "turn_id": turn,
        "state": "returned",
        "result": {"run_id": run.run_id, "ok": True, "execution_state": "completed", "output": []},
    }
    with state.actor.factory.begin() as db:
        row = db.get(AgentRunRecord, run.run_id)
        payload = json.loads(row.payload_json)
        metadata = payload["metadata"]
        metadata["runtime_requests"] = {key: earlier, **metadata["runtime_requests"]}
        row.payload_json = json.dumps(payload)
    assert reconcile_pending_chat_replies(repository=state.repository) == 1
    assert reconcile_pending_chat_replies(repository=state.repository) == 0
    current = state.repository.get(run.run_id)
    assert current.metadata["runtime_requests"][key] == earlier
    assert key not in current.metadata["delivery_receipts"]
    assert delivery_receipt(current, context["turn_id"])["state"] == "delivered"
    with state.actor.factory() as db:
        rows = db.query(AIConversation).order_by(AIConversation.id).all()
        assert [row.id for row in rows] == ack["message_ids"]
        assert rows[1].content == run.final_output["xiaox_result"]["output"]
    assert state.queue.get(run.run_id).execution_count == len(state.calls) == 1


@pytest.mark.parametrize("damage", ["status", "turn_id", "run_id", "nested"])
def test_bad_history_row_does_not_block_other_replies(runtime_entry, monkeypatch, damage):
    from app.application.task_conversation_store import TaskConversationStore
    from app.db.models import AIConversation
    from app.domain.shared_services.conversation_service import ConversationService
    from app.infrastructure.tenant_scope import tenant_scope

    state = runtime_entry
    context, queued, ack = queue_chat(state, monkeypatch)
    with monkeypatch.context() as offline:
        offline.setattr(ConversationService, "settle_queued_reply", delivery_offline)
        run = state.drain(queued["run_id"])
    with state.actor.factory.begin() as db:
        original = db.get(AIConversation, ack["message_ids"][1])
        metadata = json.loads(original.conversation_metadata)
        metadata["idempotency_key"] = "other-ack"
        for field in ("summary", "business_harness"):
            metadata[field]["turn_id"] = "other-turn"
            if damage in ("turn_id", "run_id"):
                metadata[field][damage] = "\ud800"
        if damage == "status":
            metadata["summary"]["status"] = ["queued"]
        raw = json.dumps(metadata) if damage != "nested" else "[" * 40000 + "]" * 40000
        bad = AIConversation(
            session_id=original.session_id,
            user_id=original.user_id,
            role="assistant",
            content="原记录",
            client_message_id="",
            conversation_metadata=raw,
        )
        db.add(bad)
        db.flush()
        bad_id = bad.id
    for _ in range(2):
        with tenant_scope(state.actor.tenant_id):
            page = TaskConversationStore().get_history(
                session_id=context["conversation_id"],
                user_id=state.actor.user_id,
                mod_id=context.get("mod_id", ""),
            )
        assert [r["id"] for r in page["messages"]] == [*ack["message_ids"], bad_id]
        assert page["messages"][1]["content"] == run.final_output["xiaox_result"]["output"]
        assert page["messages"][2]["content"] == "原记录"
        assert page["messages"][2]["metadata"] == "{}"
        json.dumps(page, ensure_ascii=False).encode()
    with state.actor.factory() as db:
        assert db.get(AIConversation, bad_id).conversation_metadata == raw
    assert state.queue.get(run.run_id).execution_count == len(state.calls) == 1


def test_missing_ack_key_keeps_reply_pending_until_original_is_restored(runtime_entry, monkeypatch):
    from app.application.task_conversation_store import TaskConversationStore
    from app.db.models import AIConversation
    from app.infrastructure.tenant_scope import tenant_scope

    state = runtime_entry
    context, queued, ack = queue_chat(state, monkeypatch)
    message_id = ack["message_ids"][1]
    with state.actor.factory.begin() as db:
        row = db.get(AIConversation, message_id)
        original = row.conversation_metadata
        metadata = json.loads(original)
        del metadata["idempotency_key"]
        damaged = row.conversation_metadata = json.dumps(metadata)
    run = state.drain(queued["run_id"])

    def read():
        with tenant_scope(state.actor.tenant_id):
            page = TaskConversationStore().get_history(
                session_id=context["conversation_id"],
                user_id=state.actor.user_id,
                mod_id=context.get("mod_id", ""),
            )
        assert [r["id"] for r in page["messages"]] == ack["message_ids"]
        return page["messages"][1]["content"]

    assert read() == queued["output"]
    with state.actor.factory.begin() as db:
        row = db.get(AIConversation, message_id)
        assert row.conversation_metadata == damaged
        row.conversation_metadata = original
    assert read() == run.final_output["xiaox_result"]["output"]
    assert state.queue.get(run.run_id).execution_count == len(state.calls) == 1
