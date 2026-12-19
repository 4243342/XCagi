from __future__ import annotations

import json
from contextlib import contextmanager

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.application.task_conversation_store import TaskConversationStore
from app.db.models import AIConversation, AIConversationSession, User


@pytest.fixture
def store(monkeypatch) -> TaskConversationStore:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    User.__table__.create(engine)
    AIConversationSession.__table__.create(engine)
    AIConversation.__table__.create(engine)
    session_factory = sessionmaker(bind=engine)
    with session_factory() as db:
        db.add(User(id=41, tenant_id=12, username="task-owner", password="test"))
        db.commit()

    @contextmanager
    def isolated_db():
        db = session_factory()
        try:
            yield db
        finally:
            db.close()

    monkeypatch.setattr("app.application.task_conversation_store.get_db", isolated_db)
    monkeypatch.setattr("app.domain.shared_services.conversation_service.get_db", isolated_db)
    monkeypatch.setattr(
        "app.domain.shared_services.conversation_service.notify_user", lambda **kwargs: None
    )
    return TaskConversationStore()


def test_history_recovers_persisted_terminal_reply_without_stored_turn_receipt(store):
    from app.application.ai_chat.dialogue_memory import conversation_key
    from app.infrastructure.tenant_scope import tenant_scope

    scope = {"session_id": "settled-reply", "user_id": 41}
    turn_id, run_id = "turn-settled", "run-settled"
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
    message_id = store.save_message(
        **scope, role="assistant", content="已核对完成的最终回复", metadata=metadata
    )
    with tenant_scope(12):
        receipt = store.get_history(**scope, turn_id=turn_id)["turn_receipt"]
        assert receipt["status"] == "completed"
        assert receipt["message_id"] == message_id
        assert receipt["run_id"] == run_id
        assert receipt["message"] == "已核对完成的最终回复"
        assert "turn_receipt" not in store.get_history(**scope, turn_id="other-turn")
    with tenant_scope(13):
        assert "turn_receipt" not in store.get_history(**scope, turn_id=turn_id)
