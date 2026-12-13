"""Additive conversation scope migration on disposable SQLite and PostgreSQL tables."""

import importlib.util
import os
import re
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
    spec = importlib.util.spec_from_file_location(
        "pinned_scope", path.with_name("2026_12_12_pinned_scope.py")
    )
    pinned = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pinned)
    from app.domain.conversation.builtin_sessions import BUILTIN_SESSION_IDS

    assert pinned.PINNED == BUILTIN_SESSION_IDS
    engine = sa.create_engine(url, poolclass=sa.pool.NullPool)
    with engine.connect() as conn:
        if backend == "postgresql":
            conn.exec_driver_sql("SET LOCAL search_path TO pg_temp")
        # SQLite reflects partial index SQL from sqlite_master, not sqlite_temp_master.
        # This SQLite engine is an isolated in-memory database.
        create = "CREATE TEMPORARY TABLE" if backend == "postgresql" else "CREATE TABLE"
        conn.exec_driver_sql(
            f"{create} ai_conversation_sessions "
            "(session_id VARCHAR PRIMARY KEY, user_id INTEGER, revision INTEGER, deleted_at VARCHAR)"
        )
        # Run the release checklist itself on a schema with no message body or title.
        guide = Path(__file__).parents[2] / "docs/CONVERSATION_SCOPE_MIGRATION.md"
        totals, breakdown = re.findall(r"```sql\n(.*?)```", guide.read_text(encoding="utf-8"), re.S)
        conn.exec_driver_sql(f"{create} ai_conversations (session_id VARCHAR)")
        assert conn.exec_driver_sql(totals).one() == (0, 0, 0, 0, 0, 0)
        conn.exec_driver_sql(
            "INSERT INTO ai_conversations VALUES ('shared'), ('shared'), ('missing')"
        )
        conn.exec_driver_sql(
            "INSERT INTO ai_conversation_sessions VALUES ('shared', 1, 4, 'deleted'), "
            "('other', 1, 2, NULL)"
        )
        original = conn.exec_driver_sql(totals).one()
        assert original == (2, 1, 2, 6, 3, 1)
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(conn)))
        migration.upgrade()
        migration.upgrade()
        migration.downgrade()
        migration.upgrade()
        assert conn.exec_driver_sql(totals).one() == original
        assert conn.exec_driver_sql(breakdown).all() == [("unclassified", 2, 1, 2)]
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
        monkeypatch.setattr(pinned, "op", migration.op)
        pinned.upgrade()
        pinned.upgrade()
        pinned.downgrade()
        pinned.upgrade()
        add = sa.text(
            "INSERT INTO ai_conversation_sessions "
            "(session_id, user_id, revision, scope_tenant_id, scope_mod_id, public_session_id) "
            "VALUES (:key, :owner, 0, '7', '', :sid)"
        )
        for sid in pinned.PINNED:
            for owner in [1, 2]:
                conn.execute(add, {"key": f"{sid}-{owner}", "owner": owner, "sid": sid})
        with pytest.raises(sa.exc.IntegrityError), conn.begin_nested():
            pinned.downgrade()
        for sid in ["shared", "pinned:codex"]:
            with pytest.raises(sa.exc.IntegrityError), conn.begin_nested():
                conn.execute(add, {"key": "duplicate", "owner": 2, "sid": sid})
        assert conn.scalar(sa.text("SELECT count(*) FROM ai_conversation_sessions")) == 17
        with pytest.raises(RuntimeError, match="Cannot discard"):
            migration.downgrade()
        assert conn.exec_driver_sql(
            "SELECT session_id, revision FROM ai_conversation_sessions "
            "WHERE public_session_id='shared' ORDER BY session_id"
        ).all() == [("one", 0), ("three", 0), ("two", 1)]

        conn.exec_driver_sql(
            "INSERT INTO ai_conversation_sessions "
            "(session_id, user_id, scope_tenant_id, scope_mod_id, public_session_id) VALUES "
            "('employee-memory:sample', 1, NULL, NULL, NULL), "
            "('partial', 1, '7', NULL, 'legacy'), ('missing-owner', NULL, '7', '', 'other'), "
            "('empty-tenant', 1, ' ', '', 'empty'), ('empty-public', 1, '7', '', ' ')"
        )
        conn.exec_driver_sql(
            "INSERT INTO ai_conversations VALUES ('partial'), ('employee-memory:sample'), "
            "('pinned:codex-1'), ('pinned:codex-2'), ('two')"
        )
        assert conn.exec_driver_sql(breakdown).all() == [
            ("employee_prefix", 1, 0, 1),
            ("incomplete", 4, 0, 1),
            ("scope_present", 15, 1, 3),
            ("unclassified", 2, 1, 2),
        ]
        assert conn.exec_driver_sql(totals).one() == (22, 2, 17, 7, 8, 1)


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
        with isolated() as db:
            db.add(User(id=8, username="colleague", tenant_id=1, password="unused"))
            db.commit()
        # Both signed-in members start with the same built-in chat IDs.
        for sid in (
            "pinned:codex",
            "pinned:claude",
            "pinned:cursor",
            "pinned:trae",
            "pinned:assistant",
            "pinned:cs",
        ):
            for owner in (7, 8):
                store.save_message(
                    session_id=sid,
                    user_id=owner,
                    role="user",
                    content=str(owner),
                    client_message_id="first",
                )
            assert store.delete_session(session_id=sid, user_id=7)
            assert [
                m["content"] for m in store.get_conversation(session_id=sid, user_id=8)["messages"]
            ] == ["8"]
        with pytest.raises(PermissionError):
            store.save_message(session_id="shared", user_id=8, role="user", content="blocked")
