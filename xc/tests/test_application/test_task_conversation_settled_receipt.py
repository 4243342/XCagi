from __future__ import annotations

import json

import pytest

from app.application.task_conversation_store import TaskConversationStore
from app.domain.shared_services.conversation_service import ConversationService


@pytest.fixture
def store(dialogue_db, monkeypatch) -> TaskConversationStore:
    from app.application.task_conversation_store import get_db as isolated_db

    monkeypatch.setattr("app.domain.shared_services.conversation_service.get_db", isolated_db)
    monkeypatch.setattr(
        "app.domain.shared_services.conversation_service.notify_user", lambda **kwargs: None
    )
    return TaskConversationStore()


@pytest.mark.parametrize("server_bound", [True, False])
def test_history_recovers_persisted_terminal_reply_without_stored_turn_receipt(
    store, server_bound, monkeypatch
):
    from app.application.ai_chat.dialogue_memory import conversation_key
    from app.infrastructure.tenant_scope import tenant_scope

    scope = {"session_id": "settled-reply", "user_id": 41}
    turn_id, run_id = "turn-settled", "run-settled"
    monkeypatch.setattr(
        "app.application.ai_chat.dialogue_memory.stored_turn_receipt", lambda *_: None
    )
    store.save_message(**scope, role="user", content="你好")
    key = conversation_key(
        {
            "local_user_id": 41,
            "tenant_id": "12",
            "mod_id": "",
            "session_id": scope["session_id"],
            "conversation_id": scope["session_id"],
        }
    )
    metadata = json.dumps(
        {
            "summary": {
                "turn_id": turn_id,
                "run_id": run_id,
                "status": "completed",
                "success": True,
            },
            "business_harness": {
                "queued_reply": True,
                "recall_bound": True,
                "turn_id": turn_id,
                "run_id": run_id,
                "conversation_key": key,
            },
            "ui": {"workflowAction": "runtime_reply"},
        }
    )
    reply = {"role": "assistant", "content": "已核对完成的最终回复", "metadata": metadata}
    with tenant_scope(12):
        if not server_bound:
            store.save_message(**scope, **reply)
            assert "turn_receipt" not in store.get_history(**scope, turn_id=turn_id)
            return
        (message_id,) = ConversationService().save_turn(
            session_id=scope["session_id"], user_id="41", messages=[reply]
        )
        receipt = store.get_history(**scope, turn_id=turn_id)["turn_receipt"]
        assert receipt["status"] == "completed"
        assert receipt["message_id"] == message_id
        assert receipt["run_id"] == run_id
        assert receipt["message"] == "已核对完成的最终回复"
        assert "turn_receipt" not in store.get_history(**scope, turn_id="other-turn")
    with tenant_scope(13):
        assert "turn_receipt" not in store.get_history(**scope, turn_id=turn_id)
