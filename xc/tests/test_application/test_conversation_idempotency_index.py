"""Regression tests for indexed client_message_id lookup in TaskConversationStore (#2159)."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import sessionmaker

from app.application.task_conversation_store import TaskConversationStore
from app.db import Base
from app.db.models.ai import AIConversation, AIConversationSession
from app.db.models.user import User


def test_save_message_uses_client_message_id_index_and_supports_legacy_null_rows(
    tmp_path, monkeypatch
) -> None:
    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'conv_idx.sqlite3'}")
    Base.metadata.create_all(
        engine,
        tables=[User.__table__, AIConversationSession.__table__, AIConversation.__table__],
    )
    SessionLocal = sessionmaker(bind=engine)
    with SessionLocal() as db:
        db.add(User(id=41, tenant_id=12, username="u41", password="x"))
        db.commit()
    monkeypatch.setattr("app.application.task_conversation_store.get_db", lambda: SessionLocal())

    store = TaskConversationStore()
    first_id = store.save_message(
        session_id="sess-1",
        user_id=41,
        role="user",
        content="hello",
        client_message_id="client_001",
    )
    for metadata in ("{}", "not-json", "[]"):
        unkeyed = store.save_message(
            session_id="sess-1", user_id=41, role="ai", content="reply", metadata=metadata
        )
        with SessionLocal() as db:
            assert db.get(AIConversation, unkeyed).client_message_id == ""
    # Retry with same content returns same id via indexed column.
    assert (
        store.save_message(
            session_id="sess-1",
            user_id=41,
            role="user",
            content="hello",
            client_message_id="client_001",
        )
        == first_id
    )
    # Retry with mismatched content is rejected.
    with pytest.raises(ValueError, match="does not match"):
        store.save_message(
            session_id="sess-1",
            user_id=41,
            role="user",
            content="tampered",
            client_message_id="client_001",
        )

    # Verify SQLite query plan uses ix_ai_conversations_client_message_id.
    with engine.connect() as conn:
        plan = " ".join(
            str(row)
            for row in conn.execute(
                text(
                    "EXPLAIN QUERY PLAN SELECT id FROM ai_conversations "
                    "WHERE session_id='sess-1' AND user_id='41' AND client_message_id='client_001'"
                )
            ).fetchall()
        )
        assert "ix_ai_conversations_client_message_id" in plan

    # Legacy row with NULL client_message_id column still deduplicates via metadata fallback.
    with SessionLocal() as db:
        legacy = AIConversation(
            session_id=db.get(AIConversation, first_id).session_id,
            user_id="41",
            role="user",
            content="legacy msg",
            conversation_metadata=json.dumps({"client_message_id": "legacy_001"}),
            client_message_id=None,
        )
        db.add(legacy)
        db.commit()
        legacy_id = int(legacy.id)
        # An old runtime can still emit NULL; current ORM writes derive the key.
        assert legacy.client_message_id == "legacy_001"
        legacy.client_message_id = None
        db.commit()

    assert (
        store.save_message(
            session_id="sess-1",
            user_id=41,
            role="user",
            content="legacy msg",
            client_message_id="legacy_001",
        )
        == legacy_id
    )
    engine.dispose()


def test_upgrade_indexes_legacy_metadata_in_bounded_batches_without_changing_content(tmp_path):
    path = (
        Path(__file__).parents[2] / "alembic/versions/2026_12_10_conversation_client_message_id.py"
    )
    spec = importlib.util.spec_from_file_location("conversation_client_id_migration", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    engine = create_engine(f"sqlite:///{tmp_path / 'legacy.sqlite3'}")
    originals = [
        {"pk": index, "meta": value}
        for index, value in enumerate(
            [
                json.dumps({"client_message_id": '重试-"01'}),
                "{}",
                "not-json",
                "[]",
                '{"client_message_id":12}',
            ]
            * 241,
            start=1,
        )
    ]
    try:
        with engine.begin() as db:
            db.exec_driver_sql(
                "CREATE TABLE ai_conversations (id INTEGER PRIMARY KEY, session_id TEXT, "
                "user_id TEXT, conversation_metadata TEXT)"
            )
            db.execute(
                text("INSERT INTO ai_conversations VALUES (:pk, 'original-session', '41', :meta)"),
                originals,
            )
            migration.op = Operations(MigrationContext.configure(db))
            migration.upgrade()
            migration.upgrade()
            assert (
                db.scalar(
                    text("SELECT count(*) FROM ai_conversations WHERE client_message_id IS NULL")
                )
                == 0
            )
            rows = db.execute(
                text(
                    "SELECT id, conversation_metadata, client_message_id FROM ai_conversations ORDER BY id"
                )
            ).all()
            assert [(row.id, row.conversation_metadata) for row in rows] == [
                (item["pk"], item["meta"]) for item in originals
            ]
            assert [row.client_message_id for row in rows] == ['重试-"01', "", "", "", ""] * 241
            assert any(
                item["name"] == "ix_ai_conversations_client_message_id"
                for item in inspect(db).get_indexes("ai_conversations")
            )
            migration.downgrade()
            assert db.scalar(text("SELECT count(*) FROM ai_conversations")) == len(originals)
            assert "client_message_id" not in {
                item["name"] for item in inspect(db).get_columns("ai_conversations")
            }
    finally:
        engine.dispose()
