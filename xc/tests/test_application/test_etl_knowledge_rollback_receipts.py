"""ELT may confirm a knowledge rollback only from the original durable deletion."""

from unittest.mock import MagicMock

import pytest

from app.application import dataset_rag_app_service as rag
from app.application.elt.errors import EltError
from app.application.elt.service import EltService
from app.application.elt.targets.knowledge import KnowledgeAdapter
from app.infrastructure.tenant_scope import tenant_scope
from tests.test_application.test_etl_knowledge_isolation import execute
from tests.test_application.test_etl_knowledge_isolation import service as service
from tests.test_application.test_etl_rollback_field_scope import db as db
from tests.test_application.test_etl_rollback_field_scope import persist_run


def rollback(receipt, *, owner=1, run="run-a"):
    KnowledgeAdapter().rollback_row(
        None,
        match_ref=receipt["match_ref"],
        before={},
        after=receipt["after"],
        context={"owner_user_id": owner, "run_id": run},
    )


def reopen(tmp_path, monkeypatch):
    instance = rag.DatasetRagApplicationService(
        embedder=lambda _: [1.0, 0.0],
        storage_path=tmp_path / "knowledge.json",
        allowed_roots=[tmp_path],
        rebuild_workers_enabled=False,
    )
    monkeypatch.setattr(rag, "get_dataset_rag_app_service", lambda: instance)
    return instance


def change_acl(service, receipt, acl):
    context = rag.DatasetAccessContext(
        actor_id="2", tenant_id="1", permissions=frozenset({rag.DATASET_WRITE_PERMISSION})
    )
    result = service.update_document_acl(
        "office-docking", receipt["match_ref"], acl=acl, access_context=context
    )
    assert result["success"]


@pytest.mark.parametrize("condition", ["deny", "allow", "chunk", "missing"])
def test_unconfirmed_deletion_never_completes(service, condition):
    with tenant_scope(1):
        receipt = execute("synthetic import", "run-a")
        key = receipt["match_ref"]
        if condition == "missing":
            assert service.delete_document("office-docking", key)["success"]
        elif condition == "chunk":
            with service._repository.lock:
                state = service._repository.datasets["office-docking"]
                state.chunks[0].metadata["acl"] = {"deny_actors": ["1"]}
                service._repository._persist_locked()
        else:
            change_acl(
                service,
                receipt,
                {"deny_actors": ["1"]} if condition == "deny" else {"allow_actors": ["2"]},
            )
        path = service._repository.storage_path
        before = path.read_bytes()
        with pytest.raises(EltError) as failure:
            rollback(receipt)
        assert failure.value.code == "ELT_KNOWLEDGE_ROLLBACK_FAILED"
        assert path.read_bytes() == before


def test_only_matching_deletion_survives_lost_ack(service, tmp_path, monkeypatch):
    with tenant_scope(1):
        receipt = execute("synthetic recovery", "run-a")
        persist = service._repository._persist_locked

        def lost_ack():
            persist()
            raise OSError("lost after commit")

        monkeypatch.setattr(service._repository, "_persist_locked", lost_ack)
        with pytest.raises(OSError):
            rollback(receipt)
        reopened = reopen(tmp_path, monkeypatch)
        before = reopened._repository.storage_path.read_bytes()
        rollback(receipt)
        for options in ({"owner": 2}, {"run": "run-b"}):
            with pytest.raises(EltError):
                rollback(receipt, **options)
        for field, value in (("version", 42), ("content_hash", "different")):
            with pytest.raises(EltError):
                rollback({**receipt, "after": {**receipt["after"], field: value}})
    with tenant_scope(2), pytest.raises(EltError):
        rollback(receipt)
    assert reopened._repository.storage_path.read_bytes() == before


def test_batch_keeps_completed_rows_and_retries_only_pending(db, service, tmp_path, monkeypatch):
    with tenant_scope(1):
        first = execute("first synthetic", "rollback-run")
        second = execute(
            "second synthetic", "rollback-run", action="update", match_ref=first["match_ref"]
        )
        change_acl(service, first, {"deny_actors": ["1"]})
        run, rows = persist_run(db, "knowledge", [{**r, "before": {}} for r in (first, second)])
        app = EltService(adviser=MagicMock())
        with pytest.raises(EltError):
            app.rollback(db, run_id=run.id, owner_user_id=1)
        db.expire_all()
        assert run.rollback_status == "failed"
        assert [row.execution_status for row in rows] == ["success", "rolled_back"]
        restarted = reopen(tmp_path, monkeypatch)
        change_acl(restarted, first, {})
        delete = MagicMock(wraps=restarted.delete_document)
        monkeypatch.setattr(restarted, "delete_document", delete)
        app.rollback(db, run_id=run.id, owner_user_id=1)
        db.expire_all()
        assert run.rollback_status == "completed"
        assert [row.execution_status for row in rows] == ["rolled_back", "rolled_back"]
        assert [c.kwargs["document_id"] for c in delete.call_args_list] == [first["match_ref"]]


def test_evicted_receipt_requires_reconciliation(service, monkeypatch):
    from app.application.dataset_rag import document_lifecycle

    monkeypatch.setattr(document_lifecycle, "_MAX_ELT_DELETIONS", 1)
    with tenant_scope(1):
        old = execute("first", "run-a")
        rollback(old)
        latest = execute("second", "run-b")
        rollback(latest, run="run-b")
        with pytest.raises(EltError):
            rollback(old)
        rollback(latest, run="run-b")


def test_reimport_invalidates_old_proof(service):
    with tenant_scope(1):
        deleted = execute("repeated", "run-a")
        rollback(deleted)
        replacement = execute("repeated", "run-b")
        assert deleted["match_ref"] == replacement["match_ref"]
        assert service.delete_document("office-docking", replacement["match_ref"])["success"]
        with pytest.raises(EltError):
            rollback(deleted)


def test_orphan_chunk_cannot_confirm_prior_deletion(service):
    with tenant_scope(1):
        receipt = execute("synthetic", "run-a")
        with service._repository.lock:
            chunk = service._repository.datasets["office-docking"].chunks[0]
        rollback(receipt)
        with service._repository.lock:
            service._repository.datasets["office-docking"].chunks.append(chunk)
            service._repository._persist_locked()
        with pytest.raises(EltError):
            rollback(receipt)
