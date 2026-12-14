import hashlib
import json
import sqlite3
from contextlib import closing, contextmanager

import pytest
from sqlalchemy import create_engine

import fhd_operations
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
    receipt = (tmp_path / ".deploy-receipt.json").read_bytes()
    assert identity(tmp_path) == ("c" * 40, "a" * 64, hashlib.sha256(receipt).hexdigest())
    (tmp_path / ".deploy-sha256").write_text("b" * 64)
    with pytest.raises(ValueError):
        identity(tmp_path)


@pytest.mark.parametrize(
    "change",
    ["none", "pending_before", "pending_during", "pending_symlink", "artifact", "receipt", "source"],
)
def test_publish_preserves_previous_observation_on_identity_change(tmp_path, monkeypatch, change):
    root = tmp_path / "source"
    root.mkdir()
    dest = tmp_path / "aggregate.json"
    dest.write_bytes(b"previous trusted snapshot")

    def stamp(artifact="a" * 64, **extra):
        (root / ".deploy-git-sha").write_text("c" * 40)
        (root / ".deploy-sha256").write_text(artifact)
        (root / ".deploy-receipt.json").write_text(
            json.dumps(
                dict(
                    schema="xcagi.deployment/systemd-v1",
                    source_sha="c" * 40,
                    release_artifact_sha256=artifact,
                    **extra,
                )
            )
        )

    stamp()
    monkeypatch.setattr(fhd_operations, "ROOT", root)
    monkeypatch.setattr(fhd_operations, "DEST", dest)
    monkeypatch.setenv("DATABASE_URL", "postgresql://example.invalid/test")

    class Connection:
        def exec_driver_sql(self, sql):
            assert "READ ONLY" in sql or "statement_timeout" in sql

    class Engine:
        @contextmanager
        def connect(self):
            yield Connection()

        def dispose(self):
            pass

    monkeypatch.setattr(fhd_operations, "create_engine", lambda *args, **kwargs: Engine())

    def observe(*args):
        if change == "pending_during":
            (root / ".deploy-identity-pending").touch()
        if change == "artifact":
            stamp(artifact="b" * 64)
        if change == "receipt":
            stamp(updated="new receipt")
        if change == "source":
            (root / ".deploy-git-sha").write_text("d" * 40)
        return dict(unknown=1, blocked=0, pending=2, failed=0, conflicts=0)

    monkeypatch.setattr(fhd_operations, "sample", observe)
    if change == "pending_before":
        (root / ".deploy-identity-pending").touch()
    if change == "pending_symlink":
        (root / ".deploy-identity-pending").symlink_to(root / "absent")
    if change == "none":
        fhd_operations.publish()
        payload = json.loads(dest.read_text())
        assert payload["source_sha"] == "c" * 40
        assert set(payload) == {"version", "source_sha", "counts", "observed_at"}
    else:
        with pytest.raises(ValueError):
            fhd_operations.publish()
        assert dest.read_bytes() == b"previous trusted snapshot"
