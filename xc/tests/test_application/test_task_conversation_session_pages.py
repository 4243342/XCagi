"""Session paging preserves owner visibility with a single SQL read per page."""

from __future__ import annotations

import json
from datetime import datetime

import pytest

from app.db.models import AIConversation, AIConversationSession
from tests.test_application.test_task_conversation_store import store as store


@pytest.mark.parametrize("limit", [0, 51, 501])
def test_titled_session_pages_use_one_select_per_reader(store, limit):
    from sqlalchemy import event

    from app.application.task_conversation_store import get_db
    from app.domain.shared_services.conversation_service import ConversationService

    with get_db() as db:
        engine = db.get_bind()
        db.add_all(
            AIConversationSession(
                session_id=f"titled-{i}",
                public_session_id=f"titled-{i}",
                scope_tenant_id="12",
                scope_mod_id="",
                user_id=41,
                title=f"title-{i}",
            )
            for i in range(501)
        )
        db.commit()

    statements = []

    def record(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("SELECT"):
            statements.append(statement)

    event.listen(engine, "before_cursor_execute", record)
    try:
        page = store.list_sessions(user_id=41, limit=limit)
        assert len(page) == limit and len(statements) == 1
        statements.clear()
        legacy = ConversationService().get_sessions(user_id="41", limit=limit)
        assert [row[1] for row in legacy] == [row["session_id"] for row in page]
        assert len(statements) == 1
    finally:
        event.remove(engine, "before_cursor_execute", record)


def test_session_page_matches_single_reader_for_legacy_mixed_owners(store):
    from app.application.task_conversation_store import get_db
    from app.domain.conversation.message_visibility import EMPLOYEE_MEMORY_SOURCE
    from app.domain.shared_services.conversation_service import (
        ConversationService,
        public_session_metadata,
    )

    private = json.dumps(EMPLOYEE_MEMORY_SOURCE)
    with get_db() as db:
        samples = [
            ("mixed", 41, "private", "41"),
            ("renamed", 41, "manual", "41"),
            ("blank", 41, "", "42"),
            ("unowned", None, "private", None),
            ("foreign", 42, "other", "42"),
        ]
        for sid, owner, title, private_owner in samples:
            db.add(
                AIConversationSession(
                    session_id=sid,
                    public_session_id=sid if owner else None,
                    scope_tenant_id="12" if owner else None,
                    scope_mod_id="" if owner else None,
                    user_id=owner,
                    title=title,
                    summary="legacy",
                    message_count=3,
                )
            )
            db.flush()
            for content, metadata, actor in [
                ("private", private, private_owner),
                ("public", "{}", str(owner) if owner else None),
                ("private-last", private, private_owner),
            ]:
                db.add(
                    AIConversation(
                        session_id=sid,
                        user_id=actor,
                        role="user",
                        content=content,
                        conversation_metadata=metadata,
                    )
                )
        db.add(AIConversationSession(session_id="deleted", user_id=41, deleted_at=datetime.now()))
        db.commit()
        expected = {
            session.session_id: public_session_metadata(db, session)
            for session in db.query(AIConversationSession).all()
        }
    reader = ConversationService()
    legacy = {row[1]: row[3:7] for row in reader.get_sessions(user_id="41")}
    assert legacy == {sid: expected[sid] for sid in ["mixed", "renamed", "blank"]}
    assert legacy["mixed"][:3] == ("public", "public", 1)
    assert legacy["renamed"][:3] == ("manual", "public", 1)
    assert "unowned" not in legacy
    assert expected["unowned"][:3] == ("public", "public", 1)
    assert legacy["blank"][:3] == ("public", "legacy", 3)
    page = store.list_sessions(user_id=41, limit=10)
    assert {row["session_id"] for row in page} == {"mixed", "renamed", "blank"}
    for row in page:
        assert (row["title"], row["summary"], row["message_count"]) == expected[row["session_id"]][
            :3
        ]
