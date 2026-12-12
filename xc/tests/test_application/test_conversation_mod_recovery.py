"""History APIs and recovery use the same authorized Mod scope in the shared database."""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.application.agent_orchestrator.run_lifecycle import continuation_conversation_error
from app.application.agent_orchestrator.run_models import AgentRun
from app.application.task_conversation_store import task_conversation_store as store
from app.db.models.user import Session as UserSession
from app.fastapi_app.middleware_extra import register_extra_middleware
from app.fastapi_routes.domains.conversation.conversation_routes import router
from app.infrastructure.auth.agent_mod_scope import agent_mod_execution_scope
from app.request_active_mod_ctx import reset_request_active_mod_id, set_request_active_mod_id
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor


@pytest.fixture(params=["native", "compat"])
def mod_histories(trusted_actor, monkeypatch, request):
    from app.fastapi_routes.domains.conversation.history_routes import router as compat_router

    owner = trusted_actor(role="admin")
    actors = {"": owner}
    # Keep all actors in the same enterprise store. The retired physical
    # Mod database mapping correctly blocks startup until reconciled.
    for name in ("private-a", "private-b"):
        actors[name] = trusted_actor(user_id=owner.user_id, role="admin", mod_id=name)
    monkeypatch.setattr(
        "app.domain.shared_services.conversation_service.notify_user", lambda *a, **kw: None
    )
    for name, actor in actors.items():
        with agent_mod_execution_scope(actor.principal.mod_authorization):
            store.save_message(
                session_id="shared", user_id=owner.user_id, role="user", content=name or "host"
            )
    app = FastAPI()
    if request.param == "compat":
        app.include_router(compat_router, prefix="/api")
        app.include_router(router)
    else:
        app.include_router(router)
        app.include_router(compat_router, prefix="/api")
    register_extra_middleware(app)
    with TestClient(app) as client:
        yield actors, client


def _recovery(actor, session="shared"):
    run = AgentRun(user_id=str(actor.user_id), message="resume")
    context = {
        **actor.context,
        "local_user_id": actor.user_id,
        "conversation_id": session,
        "session_id": session,
        "_conversation_revision": 0,
    }
    return continuation_conversation_error(run, context)


def test_host_and_two_mod_histories_share_only_their_own_read_delete_and_recovery(mod_histories):
    actors, client = mod_histories
    for name, actor in actors.items():
        response = client.get("/api/conversations/shared", headers=actor.headers)
        assert response.status_code == 200, response.text
        assert [row["content"] for row in response.json()["messages"]] == [name or "host"]
        assert not _recovery(actor)
    actor = actors["private-a"]
    with agent_mod_execution_scope(actor.principal.mod_authorization):
        store.save_message(
            session_id="mod-only", user_id=actor.user_id, role="user", content="private"
        )
    assert not _recovery(actor, "mod-only")
    deleted = client.delete("/api/conversations/shared", headers=actors["private-a"].headers)
    assert deleted.status_code == 200 and deleted.json()["success"]
    assert "拒绝恢复" in _recovery(actors["private-a"])
    # A coincident live host row cannot revive the deleted Mod conversation.
    assert not _recovery(actors[""]) and not _recovery(actors["private-b"])
    for name in ("", "private-b"):
        rows = client.get("/api/conversations/shared", headers=actors[name].headers).json()[
            "messages"
        ]
        assert [row["content"] for row in rows] == [name or "host"]
    late = client.post(
        "/api/ai/message/save",
        headers=actors["private-a"].headers,
        json={
            "session_id": "shared",
            "role": "assistant",
            "content": "late",
            "expected_revision": 0,
        },
    )
    assert late.status_code == 409
    assert (
        client.get("/api/conversations/shared", headers=actors["private-a"].headers).json()[
            "messages"
        ]
        == []
    )


@pytest.mark.parametrize("revoked", [False, True])
def test_forged_or_revoked_mod_cannot_read_delete_or_repair_history(mod_histories, revoked):
    actors, client = mod_histories
    selected = actors["private-a"] if revoked else actors[""]
    if revoked:
        with selected.factory.begin() as db:
            db.get(UserSession, selected.session_row_id).entitled_mod_ids_json = "[]"
    headers = {**selected.headers, "X-XCAGI-Active-Mod-Id": "private-a"}
    for method, path, body in (
        ("get", "/api/conversations/shared", None),
        ("delete", "/api/conversations/shared", None),
        ("post", "/api/conversations/shared/turns/first/persist", {"expected_revision": 0}),
        ("put", "/api/conversations/shared/title", {"title": "forged"}),
        ("get", "/api/conversations/sessions", None),
        ("post", "/api/conversations/sessions/clear", {}),
        (
            "post",
            "/api/conversations/message",
            {"session_id": "shared", "role": "user", "content": "forged"},
        ),
        ("delete", "/api/conversations/shared/messages/1", None),
    ):
        response = client.request(method, path, headers=headers, json=body)
        assert response.status_code == 403, response.text
        assert "private-a" not in response.text
    if revoked:
        assert "授权失效" in _recovery(selected)
    assert (
        client.get("/api/conversations/shared", headers=actors[""].headers).json()["messages"][0][
            "content"
        ]
        == "host"
    )


def test_host_recovery_does_not_inherit_another_mods_ambient_context(mod_histories):
    from starlette.requests import Request

    from app.http.request_context import reset_current_http_request, set_current_http_request

    actors, client = mod_histories
    assert client.delete("/api/conversations/shared", headers=actors["private-a"].headers).json()[
        "success"
    ]
    token = set_request_active_mod_id("private-a")
    request_token = set_current_http_request(
        Request({"type": "http", "path": "/api/approval/review", "headers": []})
    )
    try:
        assert not _recovery(actors[""])
        assert not _recovery(actors["private-b"])
        assert "拒绝恢复" in _recovery(actors["private-a"])
    finally:
        reset_current_http_request(request_token)
        reset_request_active_mod_id(token)


def test_compat_durable_mod_selector_cannot_replace_authenticated_database(mod_histories):
    actors, client = mod_histories
    headers = actors["private-a"].headers
    for path, body in (
        ("/api/conversations/message", {"session_id": "shared", "content": "wrong scope"}),
        ("/api/conversations/sessions/clear", {}),
    ):
        response = client.post(path, headers=headers, json={**body, "mod_id": "private-b"})
        assert response.status_code == 403
    assert (
        client.get("/api/conversations/shared", headers=actors["private-b"].headers).json()[
            "messages"
        ][0]["content"]
        == "private-b"
    )


def test_owner_tenant_change_preserves_each_transcript_and_tombstone(trusted_actor):
    from app.db.models import AIConversationSession, User

    actor = trusted_actor(tenant_id=7)
    args = {"user_id": actor.user_id, "session_id": "shared"}
    store.save_message(**args, role="user", content="first")
    with actor.factory.begin() as db:
        db.get(User, actor.user_id).tenant_id = 8
    assert store.get_conversation(**args)["messages"] == []
    store.save_message(**args, role="user", content="second")
    assert store.clear_sessions(user_id=actor.user_id) == 1
    with actor.factory.begin() as db:
        db.get(User, actor.user_id).tenant_id = 7
        sessions = db.query(AIConversationSession).filter_by(public_session_id="shared").all()
        assert {(s.scope_tenant_id, s.deleted_at is not None) for s in sessions} == {
            ("7", False),
            ("8", True),
        }
    assert [row["content"] for row in store.get_conversation(**args)["messages"]] == ["first"]


def test_unclassified_history_is_preserved_outside_host_scope(trusted_actor):
    from app.db.models import AIConversation, AIConversationSession

    actor = trusted_actor(tenant_id=7)
    args = {"user_id": actor.user_id, "session_id": "old"}
    with actor.factory.begin() as db:
        db.add(AIConversationSession(**args, revision=4))
        db.flush()
        db.add(
            AIConversation(
                session_id="old", user_id=str(actor.user_id), role="user", content="keep"
            )
        )
    assert store.get_conversation(**args)["messages"] == []
    assert store.list_sessions(user_id=actor.user_id, limit=10) == []
    assert store.clear_sessions(user_id=actor.user_id) == 0
    assert not store.delete_session(**args)
    with pytest.raises(PermissionError, match="reconcile"):
        store.save_message(**args, role="user", content="unrelated")
    with actor.factory() as db:
        assert db.query(AIConversationSession).one().revision == 4
        assert db.query(AIConversation).one().content == "keep"


def test_restart_pointer_is_independent_per_authorized_mod(mod_histories, tmp_path, monkeypatch):
    from app.application.ai_chat.active_conversation import (
        active_conversation_for,
        remember_active_conversation,
    )

    monkeypatch.setenv("XCAGI_DIALOGUE_MEMORY_DIR", str(tmp_path / "pointers"))
    actors, _ = mod_histories
    for name, actor in actors.items():
        with agent_mod_execution_scope(actor.principal.mod_authorization):
            sid = f"last-{name or 'host'}"
            store.prepare_revision(session_id=sid, user_id=actor.user_id)
            remember_active_conversation(
                {"tenant_id": actor.tenant_id, "local_user_id": actor.user_id, "mod_id": name},
                conversation_id=sid,
            )
    for name, actor in actors.items():
        with agent_mod_execution_scope(actor.principal.mod_authorization):
            assert (
                active_conversation_for(actor.user_id, tenant_id=str(actor.tenant_id), mod_id=name)
                == f"last-{name or 'host'}"
            )


def test_tenantless_platform_accounts_have_independent_private_history(trusted_actor):
    from app.db.models import AIConversationSession

    actors = [trusted_actor(role="admin", tenant_id=None) for _ in range(2)]
    for actor in actors:
        store.save_message(
            session_id="pinned:codex",
            user_id=actor.user_id,
            role="user",
            content=str(actor.user_id),
        )
    for actor in actors:
        page = store.get_conversation(session_id="pinned:codex", user_id=actor.user_id)
        assert [m["content"] for m in page["messages"]] == [str(actor.user_id)]
        with actor.factory() as db:
            row = db.query(AIConversationSession).filter_by(user_id=actor.user_id).one()
            assert row.scope_tenant_id == f"account:{actor.user_id}"
    with pytest.raises(PermissionError):
        store.prepare_revision(session_id="pinned:codex", user_id=999999)
