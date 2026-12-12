"""Recovery must retain the scope recorded by the original authenticated task."""

import pytest

from app.application.agent_orchestrator.run_lifecycle import continuation_conversation_error
from app.application.agent_orchestrator.run_models import AgentRun
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.task_conversation_store import task_conversation_store
from app.infrastructure.auth.agent_mod_scope import agent_mod_execution_scope
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor


@pytest.fixture
def frozen_conversation(trusted_actor, request):
    actor = trusted_actor(role="admin", mod_id="private-a")
    context = {
        **actor.context,
        "local_user_id": actor.user_id,
        "session_id": "owned-conversation",
        "conversation_id": "owned-conversation",
        "_conversation_revision": 0,
    }
    with agent_mod_execution_scope(actor.principal.mod_authorization):
        task_conversation_store.save_message(
            session_id=context["session_id"], user_id=actor.user_id, role="user", content="own note"
        )
    run = AgentRun(user_id=str(actor.user_id), message="resume", status="blocked")
    original = getattr(request, "param", {})
    if isinstance(original, dict):
        original = {**context, **original}
    run.metadata["runtime_context"] = original
    SQLAlchemyAgentRunRepository(session_factory=actor.factory).save(run)
    reopened = SQLAlchemyAgentRunRepository(session_factory=actor.factory).get(run.run_id)
    assert reopened.metadata["runtime_context"] == original
    return reopened, context


@pytest.mark.parametrize(
    "frozen_conversation",
    [{}, {"session_id": None}, {"conversation_id": None}],
    indirect=True,
    ids=["both-aliases", "conversation-only", "session-only"],
)
def test_recovery_accepts_the_original_persisted_scope(frozen_conversation):
    run, context = frozen_conversation
    assert continuation_conversation_error(run, context) == ""


@pytest.mark.parametrize("field", ["tenant", "mod", "session", "revision"])
def test_frozen_scope_changes_are_rejected_before_history_lookup(
    frozen_conversation, monkeypatch, field
):
    run, context = frozen_conversation
    different = {
        "tenant": {"tenant_id": "other-tenant"},
        "mod": {"mod_id": "", "active_mod_id": ""},
        "session": {"session_id": "another-session", "conversation_id": "another-session"},
        "revision": {"_conversation_revision": 1},
    }[field]

    def must_not_open(*args, **kwargs):
        pytest.fail("a different persisted scope must be rejected before opening history")

    monkeypatch.setattr("app.db.session.get_db", must_not_open)
    assert "原任务冻结的会话范围" in continuation_conversation_error(run, {**context, **different})


@pytest.mark.parametrize(
    "frozen_conversation",
    [[], {"conversation_id": "conflicting-original-alias"}],
    indirect=True,
    ids=["invalid-shape", "inconsistent-session-aliases"],
)
def test_malformed_persisted_context_is_not_treated_as_unscoped(frozen_conversation, monkeypatch):
    run, context = frozen_conversation

    def must_not_open(*args, **kwargs):
        pytest.fail("a malformed original context cannot select a history store")

    monkeypatch.setattr("app.db.session.get_db", must_not_open)
    assert "原任务冻结的会话范围" in continuation_conversation_error(run, context)


@pytest.mark.parametrize("mod_id", ["", "example-192"])
@pytest.mark.parametrize(
    ("requested_role", "stored_role"),
    [
        ("user", "user"),
        ("ai", "assistant"),
        ("bot", "assistant"),
    ],
)
def test_native_message_receipt_freezes_the_scope_of_the_new_row(
    trusted_actor, monkeypatch, mod_id, requested_role, stored_role
):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.application.agent_orchestrator import chat_trace
    from app.application.agent_orchestrator.run_models import RunContextScope
    from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run
    from app.db.models.ai import AIConversation
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
    from app.fastapi_app.middleware_extra import register_extra_middleware
    from app.fastapi_routes.domains.conversation.conversation_routes import router

    owner = trusted_actor(tenant_id=49, mod_id=mod_id)
    repo = SQLAlchemyAgentRunRepository(session_factory=owner.factory)
    monkeypatch.setattr(chat_trace, "get_agent_run_repository", lambda: repo)
    app = FastAPI()
    app.include_router(router)
    register_extra_middleware(app)
    session = "new-receipt"
    note = {
        "session_id": session,
        "role": requested_role,
        "content": "测" * 501 + "末尾\n",
        "intent": "review detail",
        "user_id": "untrusted-owner",
        "saved_message_sha256_v1": "client",
    }
    with TestClient(app) as client:
        received = client.post("/api/ai/message/save", headers=owner.headers, json=note)
        assert received.status_code == 200
        receipt = received.json()
        empty = client.post(
            "/api/ai/message/save", headers=owner.headers, json={**note, "content": ""}
        )
        assert empty.status_code == 400
    original = SQLAlchemyAgentRunRepository(session_factory=owner.factory).get(receipt["run_id"])
    assert original is not None and original.user_id == str(owner.user_id)
    assert RunContextScope(str(owner.tenant_id), mod_id, session, 0).matches(original)
    assert tenant_id_of_run(original) == str(owner.tenant_id)
    assert mod_id_of_run(original) == mod_id
    assert original.final_output["chat_payload"]["data"]["route_result"] == {
        "success": True,
        "message_id": receipt["message_id"],
        "revision": 0,
    }
    with owner.factory() as reopened:
        row = reopened.query(AIConversation).one()
        assert row.session_id == row.session.session_id
        assert row.session.scope_tenant_id == str(owner.tenant_id)
        assert row.session.scope_mod_id == mod_id
        assert (row.id, row.session.public_session_id, row.user_id, row.content) == (
            receipt["message_id"],
            session,
            str(owner.user_id),
            note["content"],
        )
        context = original.metadata["runtime_context"]
        assert context["request"]["role"] == row.role == stored_role
        evidence = {
            "message_id": row.id,
            "user_id": row.user_id,
            "tenant_id": str(owner.tenant_id),
            "mod_id": mod_id,
            "session_id": row.session.public_session_id,
            "revision": 0,
            "role": row.role,
            "intent": row.intent,
            "content": row.content,
        }
        digest = context["saved_message_sha256_v1"]
        assert digest == canonical_digest(evidence)
        assert digest != canonical_digest(
            {**evidence, "content": context["request"]["content_preview"]}
        )
