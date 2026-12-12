"""Public return shapes, protected session kinds and verified history context."""

from unittest.mock import Mock

from app.application import conversation_app_service as compat
from app.application.task_conversation_store import TaskConversationStore
from app.domain.conversation.message_visibility import EMPLOYEE_MEMORY_PREFIX
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.conversation_scope import host_session


def test_public_singleton_and_legacy_null_dates(monkeypatch):
    from app.application import get_conversation_app_service

    monkeypatch.setattr(compat, "_conversation_app_service", None)
    service = get_conversation_app_service()
    assert service is get_conversation_app_service()
    monkeypatch.setattr(compat, "_owner", lambda *a: 3)
    canonical = Mock()
    canonical.get_session_messages.return_value = [(1, "s", "3", "user", "hi", "", "{}", None)]
    monkeypatch.setattr(compat, "get_conversation_service", lambda: canonical)
    assert service.get_session_messages("s") == [(1, "user", "hi", "", "{}", None)]
    canonical.get_session_messages.assert_called_once_with("s", 50, user_id="3")


def test_private_session_is_never_deleted_or_listed(trusted_actor, monkeypatch):
    actor = trusted_actor()
    monkeypatch.setattr(compat, "_owner", lambda *a: actor.user_id)
    service = compat.ConversationApplicationService()
    private = EMPLOYEE_MEMORY_PREFIX + "protected"
    assert service.delete_session(private) is False
    assert service.get_session_messages(private) == []
    assert service.get_sessions(limit=1) == []


def test_verified_tenant_reaches_history_projection_even_if_ambient_differs(monkeypatch):
    from app.application.ai_chat import conversation_history
    from app.infrastructure import tenant_scope

    store = TaskConversationStore()
    captured = []
    monkeypatch.setattr(store, "get_conversation", lambda **kw: {"session": None, "messages": []})
    monkeypatch.setattr(tenant_scope, "current_tenant_id", lambda: 85)
    monkeypatch.setattr(
        conversation_history,
        "restore_runtime_history_files",
        lambda page, context: captured.append(context.copy()),
    )
    for selected in ("42", "", None):
        store.get_history(session_id="session", user_id=3, tenant_id=selected, mod_id="approved")
    assert [c["tenant_id"] for c in captured] == ["42", "", "85"]
    assert all(c["local_user_id"] == 3 and c["mod_id"] == "approved" for c in captured)


def test_deleted_header_hides_residual_history_and_unknown_owner_cannot_reserve(
    trusted_actor, monkeypatch
):
    from datetime import datetime

    from app.db.models import AIConversation, AIConversationSession

    actor = trusted_actor()
    owner = str(actor.user_id)
    monkeypatch.setattr(compat, "_owner", lambda *a: actor.user_id)
    service = compat.ConversationApplicationService()
    session = service.create_session(owner)
    with actor.factory.begin() as db:
        head = host_session(db, actor, session)
        head.deleted_at = datetime.now()
        storage_id = head.session_id
        db.add(AIConversation(session_id=storage_id, user_id=owner, role="user", content="residual"))
    assert service.get_session_messages(session) == []
    assert service.delete_session("never-created") is False
    with actor.factory() as db:
        assert db.query(AIConversationSession).count() == 1
        assert db.query(AIConversation).filter_by(session_id=storage_id).count() == 1


def test_native_and_compat_pass_verified_scope_to_history(trusted_actor, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.application.task_conversation_store import task_conversation_store
    from app.fastapi_routes.domains.conversation.conversation_routes import router as native
    from app.fastapi_routes.domains.conversation.history_routes import router as legacy

    actor = trusted_actor(tenant_id=17)
    app = FastAPI()
    app.include_router(native)
    app.include_router(legacy, prefix="/legacy")
    seen = []

    def read(**arguments):
        seen.append(arguments)
        return {"success": True, "messages": []}

    monkeypatch.setattr(task_conversation_store, "get_history", read)
    with TestClient(app) as client:
        for path in ("/api/conversations/own", "/legacy/conversations/own"):
            assert client.get(path, headers=actor.headers).status_code == 200
            assert (
                client.get(
                    path, headers={**actor.headers, "x-xcagi-active-mod-id": "invalid!"}
                ).status_code
                == 403
            )
    assert [(v["user_id"], v["tenant_id"], v["mod_id"]) for v in seen] == [
        (actor.user_id, "17", "")
    ] * 2
