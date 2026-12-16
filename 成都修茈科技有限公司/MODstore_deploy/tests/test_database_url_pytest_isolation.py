from __future__ import annotations

from pathlib import Path

import pytest

from modstore_server import models
from modstore_server.db import db_base as base


def test_pytest_sqlite_flag_wins_over_production_database_url(
    tmp_path: Path,
    monkeypatch,
) -> None:
    db_path = tmp_path / "isolated.sqlite3"
    monkeypatch.setenv("MODSTORE_DB_PATH", str(db_path))
    monkeypatch.setenv("DATABASE_URL", "postgresql://production.invalid/modstore")
    monkeypatch.setenv("MODSTORE_PYTEST_USE_SQLITE", "1")

    expected = f"sqlite:///{db_path}"
    assert base.database_url() == expected
    assert models.database_url() == expected


def test_reuse_session_pool_for_same_postgres_config_and_replace_on_change(monkeypatch):
    from types import SimpleNamespace

    from sqlalchemy.engine import URL

    # Engine construction is lazy. No connection is made to this test endpoint.
    compat = SimpleNamespace()
    monkeypatch.setattr(base, "_models_module", lambda: compat)
    for name in ("_engine", "_SessionFactory", "_compatibility_engine_override"):
        monkeypatch.setattr(base, name, None)
    monkeypatch.delenv("MODSTORE_PYTEST_USE_SQLITE", raising=False)
    url = URL.create(
        "postgresql+psycopg2",
        username="fixture",
        password="example@only",
        host="db.invalid",
        database="fixture",
        query={"options": "-csearch_path=one"},
    )
    monkeypatch.setenv("DATABASE_URL", url.render_as_string(hide_password=False))
    try:
        first = base.get_session_factory()
        engine = first.kw["bind"]
        pool = engine.pool
        for _ in range(10):
            assert base.get_session_factory() is first
            assert base.get_engine().pool is pool
        rotated = url.set(password="rotated@example")
        monkeypatch.setenv("DATABASE_URL", rotated.render_as_string(hide_password=False))
        second = base.get_session_factory()
        assert second is not first
        assert engine.pool is not pool
        assert second.kw["bind"].url == rotated
        changed = rotated.update_query_dict({"options": "-csearch_path=two"})
        monkeypatch.setenv("DATABASE_URL", changed.render_as_string(hide_password=False))
        assert base.get_session_factory() is not second
        assert base.get_engine().url == changed
        assert compat._engine is base.get_engine()
    finally:
        if base._engine is not None:
            base._engine.dispose()


@pytest.mark.parametrize("upgrade_path", ["alembic", "startup"])
def test_single_table_owner_and_legacy_column_round_trip(monkeypatch, tmp_path, upgrade_path):
    import ast

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from alembic import command
    from alembic.config import Config
    from modstore_server.db import catalog, identity, knowledge

    owners = {}
    for path in Path(models.__file__).parent.rglob("*.py"):
        source = path.read_text(encoding="utf-8")
        if "__tablename__" not in source:
            continue
        for stmt in ast.walk(ast.parse(source)):
            if (
                isinstance(stmt, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == "__tablename__" for t in stmt.targets)
                and isinstance(stmt.value, ast.Constant)
            ):
                name = stmt.value.value
                assert name not in owners, (name, owners.get(name), path)
                owners[name] = path

    assert models.Base is base.Base
    assert models.User is identity.User
    assert models.KnowledgeCollection is knowledge.KnowledgeCollection
    assert {
        "users",
        "knowledge_collections",
        "transactions",
        "event_outbox",
    } <= owners.keys()
    url = f"sqlite:///{tmp_path / 'legacy.sqlite'}"
    monkeypatch.setenv("MODSTORE_DATABASE_URL", url)
    config = Config()
    config.set_main_option("script_location", str(Path(models.__file__).parents[1] / "alembic"))
    engine = create_engine(url)
    base.Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(catalog, "get_session_factory", lambda: factory)
    monkeypatch.setattr(base, "get_engine", lambda db_path=None: engine)
    monkeypatch.setattr(base, "get_session_factory", lambda db_path=None: factory)

    def upgrade():
        if upgrade_path == "alembic":
            command.stamp(config, "20261207_enterprise_solutions")
            command.upgrade(config, "20261216_unified_models")
        else:
            base.init_db()

    with factory.begin() as session:
        session.add(models.User(id=1, username="fixture", password_hash="unused"))
        session.add(
            models.KnowledgeCollection(id=1, name="fixture", owner_kind="user", owner_id="1")
        )
    with engine.begin() as conn:
        for table, columns in (
            ("users", ("avatar_path", "avatar_version")),
            (
                "knowledge_collections",
                ("embedding_provider", "embedding_source", "chunk_config"),
            ),
        ):
            for column in columns:
                conn.exec_driver_sql(f"ALTER TABLE {table} DROP COLUMN {column}")
    upgrade()
    with factory.begin() as session:
        user = session.get(models.User, 1)
        assert (user.avatar_path, user.avatar_version) == ("", 0)
        user.avatar_path, user.avatar_version = "demo.png", 2
        collection = session.get(models.KnowledgeCollection, 1)
        collection.embedding_provider, collection.embedding_source = "local", "fixture"
        collection.chunk_config = '{"strategy":"default"}'
    # Simulate a partially upgraded installation with populated columns.
    upgrade()
    with factory() as session:
        user = session.get(models.User, 1)
        assert (user.avatar_path, user.avatar_version) == ("demo.png", 2)
        collection = session.get(models.KnowledgeCollection, 1)
        assert (collection.embedding_provider, collection.embedding_source) == (
            "local",
            "fixture",
        )
        assert collection.chunk_config == '{"strategy":"default"}'
    assert catalog.add_user_mod(1, "demo").id == catalog.add_user_mod(1, "demo").id
    assert catalog.get_user_mod_ids(1) == ["demo"]
    assert catalog.remove_user_mod(1, "demo")
    assert not catalog.user_owns_mod(1, "demo")
