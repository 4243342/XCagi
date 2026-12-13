import json
import sqlite3
from contextlib import closing

import pytest
from sqlalchemy import create_engine

from fhd_operations import identity, sample


def test_sample_counts_only(tmp_path):
    file = tmp_path / "test.db"
    with closing(sqlite3.connect(file)) as db:
        db.executescript("""
        CREATE TABLE sync_inbox(status TEXT);
        CREATE TABLE sync_outbox(status TEXT, body TEXT);
        INSERT INTO sync_inbox VALUES ('conflict'),('applied');
        INSERT INTO sync_outbox VALUES ('failed','private'),('sent','test'),('pending','test');
        """)
    with create_engine("sqlite://").connect() as connection:
        connection.exec_driver_sql("CREATE TABLE agent_task_executions(state TEXT)")
        connection.exec_driver_sql(
            "INSERT INTO agent_task_executions VALUES ('unknown'), ('unknown'), ('blocked'), ('succeeded')"
        )
        assert sample(connection, file) == dict(
            unknown=2, blocked=1, pending=1, failed=1, conflicts=1
        )
        with pytest.raises(sqlite3.OperationalError):
            sample(connection, tmp_path / "missing.db")
        assert not (tmp_path / "missing.db").exists()


def test_identity_requires_deployment_match(tmp_path):
    (tmp_path / ".deploy-git-sha").write_text("c" * 40)
    (tmp_path / ".deploy-sha256").write_text("a" * 64)
    (tmp_path / ".deploy-receipt.json").write_text(
        json.dumps(
            dict(
                schema="xcagi.deployment/systemd-v1",
                source_sha="c" * 40,
                release_artifact_sha256="a" * 64,
            )
        )
    )
    assert identity(tmp_path) == "c" * 40
    (tmp_path / ".deploy-sha256").write_text("b" * 64)
    with pytest.raises(ValueError):
        identity(tmp_path)
