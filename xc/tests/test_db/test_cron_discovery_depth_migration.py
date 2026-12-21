"""Keep cron index parsing failures separate from authoritative run writes."""

import importlib.util
import json
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.db.cron_discovery_index import (
    INDEX,
    FUNCTION,
    _POSTGRES_FUNCTION,
    create_index,
    indexed_due_candidates,
    install,
    installed,
)
from tests.fixtures.task_admission import admission_sessions as admission_sessions


def test_cron_depth_repair_preserves_raw_runs_and_existing_index(admission_sessions, monkeypatch):
    path = Path(__file__).parents[2] / "alembic/versions/2026_12_21_cron_index_depth.py"
    spec = importlib.util.spec_from_file_location("cron_index_depth_migration", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    def payload(job):
        return json.dumps({"metadata": {"cron_occurrence": {"job_id": job}}})

    deep = '{"metadata":{},"payload":' + "[" * 20000 + "0" + "]" * 20000 + "}"
    with admission_sessions() as db:
        bind = db.connection()
        postgres = bind.dialect.name == "postgresql"
        bind.exec_driver_sql("CREATE TABLE agent_runs (run_id VARCHAR PRIMARY KEY, payload_json VARCHAR)")
        bind.exec_driver_sql(
            "CREATE TABLE agent_tasks (id INTEGER PRIMARY KEY, active_run_id VARCHAR, source VARCHAR)"
        )
        install(bind)
        assert installed(bind)
        if postgres:
            # Restore the exact former exception clause to simulate a database
            # where the previous revision has already been applied.
            old = _POSTGRES_FUNCTION.replace(
                "data_exception OR statement_too_complex", "data_exception"
            )
            assert old != _POSTGRES_FUNCTION
            bind.exec_driver_sql(old)
        for run, job in (("healthy", "first"), ("damaged", "second"), ("foreign", "first")):
            bind.execute(
                sa.text("INSERT INTO agent_runs VALUES (:run, :value)"),
                {"run": run, "value": payload(job)},
            )
        bind.exec_driver_sql(
            "INSERT INTO agent_tasks VALUES (1, 'healthy', 'employee_cron'), "
            "(2, 'damaged', 'employee_cron'), (3, 'foreign', 'ordinary')"
        )
        keys = ["first", "second"]
        assert set(indexed_due_candidates(db, keys)) == {(1, "first"), (2, "second")}
        update = sa.text("UPDATE agent_runs SET payload_json=:value WHERE run_id='damaged'")
        if postgres:
            with pytest.raises(sa.exc.OperationalError) as error, bind.begin_nested():
                bind.execute(update, {"value": deep})
            assert error.value.orig.sqlstate == "54001"
            assert bind.scalar(sa.text(
                "SELECT payload_json FROM agent_runs WHERE run_id='damaged'"
            )) == payload("second")

        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(bind)))
        migration.upgrade()
        bind.execute(update, {"value": deep})
        assert set(indexed_due_candidates(db, keys)) == {(1, "first"), (2, None)}
        assert set(indexed_due_candidates(db, ["unrelated"])) == {(2, None)}
        assert bind.scalar(sa.text(
            "SELECT payload_json FROM agent_runs WHERE run_id='damaged'"
        )) == deep

        # Re-upgrade with the deep row already persisted, then retain the safe
        # index contract on application rollback without discarding any data.
        migration.downgrade()
        migration.upgrade()
        assert installed(bind)
        assert set(indexed_due_candidates(db, keys)) == {(1, "first"), (2, None)}
        assert bind.scalar(sa.text(
            "SELECT payload_json FROM agent_runs WHERE run_id='damaged'"
        )) == deep
        bind.execute(update, {"value": "{"})
        assert set(indexed_due_candidates(db, keys)) == {(1, "first"), (2, None)}
        bind.execute(update, {"value": payload("second")})
        assert set(indexed_due_candidates(db, keys)) == {(1, "first"), (2, "second")}
        assert bind.scalar(sa.text("SELECT count(*) FROM agent_runs")) == 3

        if postgres:
            # Missing index: reuse the same canonical install path.
            bind.exec_driver_sql(f"DROP INDEX {INDEX}")
            assert not installed(bind)
            migration.upgrade()
            assert installed(bind)

            # Simulate an interrupted online deployment in this isolated schema:
            # commit a deep row while no derived index exists, then build the
            # old throwing expression concurrently. A failed concurrent build
            # leaves an actual invalid catalog entry, not a mocked status.
            bind.exec_driver_sql(f"DROP INDEX {INDEX}")
            bind.exec_driver_sql(old)
            bind.execute(update, {"value": deep})
            engine = db.get_bind()
            db.commit()
            with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as online:
                with pytest.raises(sa.exc.OperationalError) as error:
                    create_index(
                        online, INDEX, "agent_runs",
                        f"({FUNCTION}(payload_json)), run_id", online=True,
                    )
                assert error.value.orig.sqlstate == "54001"

            bind = db.connection()
            invalid = bind.scalar(sa.text("""
                SELECT NOT indisvalid FROM pg_index
                WHERE indrelid=to_regclass('agent_runs') AND indexrelid=to_regclass(:name)
            """), {"name": INDEX})
            assert invalid is True
            assert not installed(bind)
            monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(bind)))
            migration.upgrade()
            assert installed(bind)
            assert set(indexed_due_candidates(db, keys)) == {(1, "first"), (2, None)}
            assert bind.scalar(sa.text(
                "SELECT payload_json FROM agent_runs WHERE run_id='damaged'"
            )) == deep
            assert bind.scalar(sa.text("SELECT count(*) FROM agent_runs")) == 3
            bind.execute(update, {"value": payload("second")})
            assert set(indexed_due_candidates(db, keys)) == {(1, "first"), (2, "second")}
