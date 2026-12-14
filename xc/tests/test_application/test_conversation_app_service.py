"""The published compatibility service presents the same durable conversation."""

import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Barrier
from unittest.mock import Mock

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app.application import ConversationApplicationService, get_conversation_app_service
from app.application.task_conversation_store import task_conversation_store
from app.db.models import AIConversation
from app.domain.shared_services.conversation_service import ConversationRevisionError
from app.http.request_context import reset_current_http_request, set_current_http_request
from app.neuro_bus import application_neuro_bridge
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.conversation_scope import host_session


@contextmanager
def _request(headers):
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/compat-test",
            "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
        }
    )
    token = set_current_http_request(request)
    try:
        yield request
    finally:
        reset_current_http_request(token)


def test_public_import_round_trip_and_revision_fence(trusted_actor, monkeypatch):
    actor = trusted_actor()
    owner = str(actor.user_id)
    service = get_conversation_app_service()
    notify = Mock()
    monkeypatch.setattr(application_neuro_bridge, "neuro_notify_conversation_message_saved", notify)
    with _request(actor.headers):
        session = service.create_session()
        assert service.get_or_create_session() == session
        first = service.save_message(session, owner, "user", "one", "note", '{"label": "中文"}')
        second = service.save_message(session, owner, "user", "two")
        assert notify.call_count == 2
        notify.assert_called_with(session, owner, "user", "", message_id=second)
        messages = service.get_session_messages(session)
        assert [row[0] for row in messages] == [first, second]
        assert messages[0][1:4] == ("user", "one", "note")
        assert json.loads(messages[0][4]) == {"label": "中文"}
        assert messages[0][5] is not None
        assert service.get_session_messages(session, 1) == [messages[1]]
        assert [
            row["id"]
            for row in task_conversation_store.get_conversation(
                session_id=session, user_id=actor.user_id
            )["messages"]
        ] == [first, second]
        [summary] = service.get_sessions()
        assert summary["session_id"] == session and summary["user_id"] == actor.user_id
        assert set(summary) == {"session_id", "user_id", "created_at", "updated_at"}
        assert service.delete_session(session) is True
        assert service.delete_session(session) is False
        assert service.get_session_messages(session) == []
        assert service.get_sessions() == []
        with pytest.raises(ConversationRevisionError):
            service.save_message(session, owner, "user", "late")
        assert notify.call_count == 2
    with actor.factory() as db:
        head = host_session(db, actor, session)
        assert head.deleted_at is not None and head.revision == 1
        assert db.query(AIConversation).filter_by(session_id=head.session_id).count() == 0


def test_scope_comes_from_current_request_and_never_from_session(trusted_actor):
    actor = trusted_actor()
    other = trusted_actor()
    service = ConversationApplicationService()
    session = service.create_session(str(actor.user_id))
    with _request(other.headers):
        assert service.get_session_messages(session) == []
        assert service.delete_session(session) is False
        with pytest.raises(PermissionError):
            service.save_message(session, str(actor.user_id), "user", "wrong account")
    with _request({}):
        with pytest.raises(HTTPException) as error:
            service.get_session_messages(session)
        assert error.value.status_code == 401
    assert service.get_session_messages(session) == []
    assert service.delete_session(session) is False
    assert service.get_sessions() == []
    with pytest.raises(PermissionError):
        service.create_session()
    with actor.factory() as db:
        assert host_session(db, actor, session).deleted_at is None


def test_permitted_metadata_and_failed_notifications(trusted_actor, monkeypatch):
    from app.utils.operational_errors import RECOVERABLE_ERRORS

    actor = trusted_actor()
    owner = str(actor.user_id)
    service = ConversationApplicationService()
    session = service.create_session(owner)
    notify = Mock(side_effect=OSError("observation unavailable"))
    assert issubclass(OSError, RECOVERABLE_ERRORS)
    monkeypatch.setattr(application_neuro_bridge, "neuro_notify_conversation_message_saved", notify)
    mid = service.save_message(
        session,
        owner,
        "user",
        "valid",
        metadata='{"source":"client","business_harness":{"recall_bound":true,"label":"kept"}}',
    )
    with pytest.raises(ValueError):
        service.save_message(session, owner, "user", "invalid", metadata="not valid json")
    with actor.factory() as db:
        head = host_session(db, actor, session)
        [message] = db.query(AIConversation).filter_by(session_id=head.session_id).all()
        assert message.id == mid and json.loads(message.conversation_metadata) == {
            "source": "client",
            "business_harness": {"label": "kept"},
        }
    assert notify.call_count == 1


def test_concurrent_get_or_create_then_list_newest_created(trusted_actor):
    actor = trusted_actor()
    owner = str(actor.user_id)
    barrier = Barrier(4)

    def open_first():
        barrier.wait(timeout=10)
        return ConversationApplicationService().get_or_create_session(owner)

    with ThreadPoolExecutor(max_workers=4) as workers:
        ids = [job.result(timeout=20) for job in [workers.submit(open_first) for _ in range(4)]]
    assert len(set(ids)) == 1
    service = ConversationApplicationService()
    newer = service.create_session(owner)
    assert newer != ids[0]
    assert service.get_or_create_session(owner) == newer
    assert [s["session_id"] for s in service.get_sessions(owner, 2)] == [newer, ids[0]]
    assert [s["session_id"] for s in service.get_sessions(owner, 1)] == [newer]
