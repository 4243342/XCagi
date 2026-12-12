"""Additive conversation scope migration on disposable SQLite and PostgreSQL tables."""

import importlib.util
import os
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations


@pytest.mark.parametrize("backend", ["sqlite", "postgresql"])
def test_scope_migration_preserves_unclassified_sessions_and_scoped_tombstones(
    backend, monkeypatch
):
    url = "sqlite://" if backend == "sqlite" else os.getenv("XCAGI_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("PostgreSQL test server unavailable")
    if backend == "postgresql":
        assert (sa.engine.make_url(url).database or "").endswith("_test")
    path = Path(__file__).parents[2] / "alembic/versions/2026_12_12_conversation_scope.py"
    spec = importlib.util.spec_from_file_location("conversation_scope_migration", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    engine = sa.create_engine(url, poolclass=sa.pool.NullPool)
    with engine.connect() as conn:
        if backend == "postgresql":
            conn.exec_driver_sql("SET LOCAL search_path TO pg_temp")
        conn.exec_driver_sql(
            "CREATE TEMPORARY TABLE ai_conversation_sessions "
            "(session_id VARCHAR PRIMARY KEY, user_id INTEGER, revision INTEGER, deleted_at VARCHAR)"
        )
        conn.exec_driver_sql(
            "INSERT INTO ai_conversation_sessions VALUES ('shared', 1, 4, 'deleted'), "
            "('other', 1, 2, NULL)"
        )
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(conn)))
        migration.upgrade()
        migration.upgrade()
        migration.downgrade()
        migration.upgrade()
        assert conn.exec_driver_sql(
            "SELECT * FROM ai_conversation_sessions ORDER BY session_id"
        ).all() == [
            ("other", 1, 2, None, None, None, None),
            ("shared", 1, 4, "deleted", None, None, None),
        ]
        insert = sa.text(
            "INSERT INTO ai_conversation_sessions "
            "(session_id, user_id, revision, scope_tenant_id, scope_mod_id, public_session_id) "
            "VALUES (:key, 1, 0, :tenant, :mod, 'shared')"
        )
        for key, tenant, mod in [("one", "7", ""), ("two", "7", "a"), ("three", "8", "a")]:
            conn.execute(insert, {"key": key, "tenant": tenant, "mod": mod})
        conn.exec_driver_sql(
            "UPDATE ai_conversation_sessions SET deleted_at='deleted', revision=1 WHERE session_id='two'"
        )
        with pytest.raises(sa.exc.IntegrityError), conn.begin_nested():
            conn.execute(insert, {"key": "late", "tenant": "7", "mod": "a"})
        with pytest.raises(RuntimeError, match="Cannot discard"):
            migration.downgrade()
        assert conn.exec_driver_sql(
            "SELECT session_id, revision FROM ai_conversation_sessions "
            "WHERE public_session_id='shared' ORDER BY session_id"
        ).all() == [("one", 0), ("three", 0), ("two", 1)]


@pytest.mark.parametrize("backend", ["sqlite", "postgresql"])
def test_shared_store_locks_and_reads_original_scoped_rows(backend, monkeypatch):
    from contextlib import contextmanager

    from sqlalchemy.orm import Session

    from app.application.task_conversation_store import TaskConversationStore
    from app.db.models import AIConversation, AIConversationSession, User
    from app.domain.shared_services.conversation_service import ConversationRevisionError

    url = "sqlite://" if backend == "sqlite" else os.getenv("XCAGI_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("PostgreSQL test server unavailable")
    if backend == "postgresql":
        assert (sa.engine.make_url(url).database or "").endswith("_test")
    engine = sa.create_engine(url, poolclass=sa.pool.NullPool)
    with engine.connect() as conn:
        if backend == "postgresql":
            conn.exec_driver_sql("SET search_path TO pg_temp")
        for model in (User, AIConversationSession, AIConversation):
            # Temporary clones are connection-local. No customer tables are altered.
            ddl = str(sa.schema.CreateTable(model.__table__).compile(conn))
            conn.exec_driver_sql(ddl.replace("CREATE TABLE", "CREATE TEMPORARY TABLE", 1))
        for index in AIConversationSession.__table__.indexes:
            conn.execute(sa.schema.CreateIndex(index))
        conn.commit()

        @contextmanager
        def isolated():
            with Session(conn) as db:
                yield db

        monkeypatch.setattr("app.application.task_conversation_store.get_db", isolated)
        with isolated() as db:
            db.add(User(id=7, username="synthetic", tenant_id=1, password="unused"))
            db.commit()
        store = TaskConversationStore()
        args = {"session_id": "shared", "user_id": 7}
        original = store.save_message(**args, role="user", content="one", client_message_id="m")
        with isolated() as db:
            db.get(User, 7).tenant_id = 2
            db.commit()
        other = store.save_message(**args, role="user", content="two", client_message_id="m")
        assert original != other
        assert store.delete_session(**args)
        with pytest.raises(ConversationRevisionError):
            store.save_message(**args, role="assistant", content="late", expected_revision=0)
        with isolated() as db:
            db.get(User, 7).tenant_id = 1
            db.commit()
        page = store.get_conversation(**args)
        assert [(m["id"], m["content"], m["session_id"]) for m in page["messages"]] == [
            (original, "one", "shared")
        ]
