"""Verify committed file observations when a writer replaces the source mid-scan."""

import os

import pytest

from app.application.local_file_access import indexer, service
from app.infrastructure.tenant_scope import tenant_scope


def _write(path, text):
    path.write_text(text, encoding="utf-8")
    return path


@pytest.mark.parametrize("phase", ["digest", "parse", "ingest"])
def test_indexer_defers_changing_files_and_retries_the_original_receipt(
    tmp_path, monkeypatch, phase
):
    import hashlib
    import json

    from sqlalchemy import event
    from sqlalchemy.orm import Session

    from app.db.models.neuro_event_log import NeuroEventLog
    from app.db.session import get_host_db
    from app.infrastructure import enterprise_cognition_events as sources

    changing = _write(tmp_path / "changing.txt", "first")
    stable = _write(tmp_path / "stable.txt", "stable")
    calls = []
    original_digest = indexer._sha256
    original_extract = indexer.extract_text
    pending = True

    def replace_in_step(step):
        nonlocal pending
        if pending and phase == step:
            pending = False
            previous = changing.stat()
            replacement = _write(tmp_path / "replacement.tmp", "final")
            os.utime(replacement, ns=(previous.st_atime_ns, previous.st_mtime_ns))
            replacement.replace(changing)

    def digest(path):
        result = original_digest(path)
        if path == changing:
            replace_in_step("digest")
        return result

    def extract(path):
        result = original_extract(path)
        if path == changing:
            replace_in_step("parse")
        return result

    class Dataset:
        def ingest_document(self, **kwargs):
            if kwargs["source"] == str(changing):
                calls.append(kwargs)
                replace_in_step("ingest")
                return {"success": True, "document": {"document_id": "canonical-receipt"}}
            return {"success": True, "document": {"document_id": kwargs["document_id"]}}

    def indexed_hashes():
        with get_host_db() as db:
            rows = db.query(NeuroEventLog).filter(NeuroEventLog.event_type == indexer.FILE_EVENT)
            bodies = [json.loads(row.payload) for row in rows]
            return sorted(
                item["sha256"]
                for item in bodies
                if item["grant_id"] == grant["id"] and item["status"] == "indexed"
            )

    monkeypatch.setattr(indexer, "_sha256", digest)
    monkeypatch.setattr(indexer, "extract_text", extract)
    monkeypatch.setattr(
        "app.application.dataset_rag_app_service.get_dataset_rag_app_service", Dataset
    )
    monkeypatch.setattr(
        "app.neuro_bus.application_neuro_bridge.publish_neuro_event", lambda *args: False
    )
    sources.install_source_observer()
    try:
        with tenant_scope(1):
            grant = service.create_grant(
                owner_id=7, tenant=1, mode="folder", root_path=str(tmp_path)
            )
            indexer._sync_grant(grant["id"], 7, 1)
            row = indexer._existing_document(grant["id"], 7, 1, str(changing))
            assert row.status == "error"
            assert indexed_hashes() == [original_digest(stable)]
            assert len(calls) == int(phase == "ingest")
            if phase == "ingest":
                assert row.document_id == "canonical-receipt"
            indexer._sync_grant(grant["id"], 7, 1)
            indexer._sync_grant(grant["id"], 7, 1)
            row = indexer._existing_document(grant["id"], 7, 1, str(changing))
            assert row.status == "indexed" and row.attempt_count == 0
            assert row.sha256 == hashlib.sha256(b"final").hexdigest()
            assert indexed_hashes() == sorted([original_digest(stable), row.sha256])
            assert len(calls) == 1 + int(phase == "ingest")
            assert calls[-1]["text"].strip() == "final"
            if phase == "ingest":
                assert calls[-1]["document_id"] == "canonical-receipt"
    finally:
        for name, handler in (
            ("before_commit", sources._record_inventory_sources),
            ("after_flush", sources._capture),
            ("after_flush_postexec", sources._finalize_file_observations),
            ("after_commit", sources._committed),
            ("after_soft_rollback", sources._rolled_back),
        ):
            event.remove(Session, name, handler)


def test_local_file_mtime_migration_preserves_history_and_nanoseconds(monkeypatch):
    import importlib.util
    from pathlib import Path

    import sqlalchemy as sa
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    from app.db import engine

    path = Path(__file__).parents[2] / "alembic/versions/2026_12_12_local_file_mtime.py"
    spec = importlib.util.spec_from_file_location("local_file_mtime_migration", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    # Use a dedicated connection and a temporary table, never the host table.
    isolated = sa.create_engine(engine.url, poolclass=sa.pool.NullPool)
    with isolated.connect() as conn:
        conn.exec_driver_sql(
            "CREATE TEMPORARY TABLE local_file_documents (mtime_ns INTEGER NOT NULL DEFAULT 0)"
        )
        conn.exec_driver_sql("INSERT INTO local_file_documents DEFAULT VALUES")
        conn.exec_driver_sql("INSERT INTO local_file_documents VALUES (123456789)")
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(conn)))
        migration.upgrade()
        migration.upgrade()
        migration.downgrade()
        migration.upgrade()
        stamp = 1_790_000_000_123_456_789
        conn.execute(sa.text("INSERT INTO local_file_documents VALUES (:stamp)"), {"stamp": stamp})
        if conn.dialect.name == "postgresql":
            with pytest.raises(sa.exc.DataError), conn.begin_nested():
                migration.downgrade()
        else:
            migration.downgrade()
        assert conn.scalars(
            sa.text("SELECT mtime_ns FROM local_file_documents ORDER BY mtime_ns")
        ).all() == [0, 123456789, stamp]


@pytest.mark.parametrize("change", ["revoke", "device", "disabled", "unavailable"])
def test_late_ingest_after_grant_change_preserves_cleanup_without_indexing(
    tmp_path, monkeypatch, change
):
    from app.db.models.local_file import LocalFileGrant
    from app.db.models.user import User
    from app.db.session import get_db

    owner = {"revoke": 83109, "device": 83110, "disabled": 83111, "unavailable": 83112}[change]
    with tenant_scope(1), get_db() as db:
        db.add(
            User(id=owner, username=f"source-{owner}", password="hash", tenant_id=1, is_active=True)
        )
    device = "original-device"
    monkeypatch.setattr("app.utils.deployment.is_desktop_mode", lambda: True)
    monkeypatch.setattr(
        "app.utils.device_system.device_identity.get_stable_device_id", lambda: device
    )
    monkeypatch.setattr(indexer, "request_purge", lambda *_: True)
    doc = _write(tmp_path / "source.txt", "before")
    deleted = []

    class Dataset:
        def ingest_document(self, **kwargs):
            nonlocal device
            if change == "unavailable":
                if holder.get_bind().dialect.name == "postgresql":
                    holder.query(User).filter(User.id == owner).with_for_update().one()
                else:
                    device = "different-desktop"
            elif change == "revoke":
                service.revoke_grant(owner_id=owner, tenant=1, grant_id=grant_id)
            elif change == "disabled":
                with get_db() as db:
                    db.get(User, owner).is_active = False
            else:
                with get_db() as db:
                    db.get(LocalFileGrant, grant_id).device_id = "other-device"
            return {"success": True, "document": {"document_id": "late-receipt"}}

        def delete_document(self, dataset, document_id, **kwargs):
            deleted.append((document_id, kwargs["expected_metadata"]))
            return {"success": True}

    monkeypatch.setattr(
        "app.application.dataset_rag_app_service.get_dataset_rag_app_service", Dataset
    )
    with tenant_scope(1):
        grant_id = service.create_grant(
            owner_id=owner, tenant=1, mode="folder", root_path=str(tmp_path)
        )["id"]
        with get_db() as holder:
            indexer._sync_grant(grant_id, owner, 1)
        row = indexer._existing_document(grant_id, owner, 1, str(doc))
        assert row.status == "error"
        assert row.document_id == "late-receipt"
        assert row.last_indexed_at is None
        assert not row.sha256
        if change == "disabled":
            with get_db() as db:
                db.get(User, owner).is_active = True
            service.revoke_grant(owner_id=owner, tenant=1, grant_id=grant_id)
        if change == "unavailable":
            device = "original-device"
            service.revoke_grant(owner_id=owner, tenant=1, grant_id=grant_id)
        if change == "device":
            with get_db() as db:
                db.get(LocalFileGrant, grant_id).device_id = device
            service.revoke_grant(owner_id=owner, tenant=1, grant_id=grant_id)
        indexer._purge_grant(grant_id, owner, 1)
        assert deleted == [("late-receipt", {"grant_id": grant_id, "local_file": True})]
        assert indexer._existing_document(grant_id, owner, 1, str(doc)) is None
