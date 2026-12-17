"""Dataset components retain durable state across independently composed services."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from app.application.dataset_rag.document_lifecycle import DocumentLifecycle
from app.application.dataset_rag.document_parser import DocumentParser
from app.application.dataset_rag.models import _renumber_chunks
from app.application.dataset_rag.repository import DatasetRepository
from app.application.dataset_rag.retrieval import DatasetRetrieval
from app.application.dataset_rag.vector_index import VectorIndexService
from app.application.dataset_rag_app_service import DatasetRagApplicationService
from app.infrastructure.rag import SemanticChunker
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor


def test_agent_rebuild_consumes_the_configured_foreground_store(tmp_path, monkeypatch):
    import time

    from app.application import dataset_rag_app_service as service_module
    from app.domain.app_pure.dataset_rag_queue import ensure_host_worker, stop_host_workers

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATASET_RAG_STORE_PATH", f"  {tmp_path / 'knowledge.json'}  ")
    monkeypatch.setattr(service_module, "get_default_embedder", lambda: lambda text: [1.0])
    service = DatasetRagApplicationService(rebuild_workers_enabled=False)
    access = service_module.DatasetAccessContext(
        tenant_id="reader", permissions=frozenset({"dataset.read", "dataset.write"})
    )
    assert service.ingest_document(
        dataset_id="stock", text="Inventory policy", access_context=access
    )["success"]
    job = service.start_rebuild_index(dataset_id="stock", background=True, access_context=access)
    job_id = job["job"]["job_id"]
    assert job["job"]["status"] == "queued"

    try:
        ensure_host_worker()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            job = service.get_rebuild_job("stock", job_id, access_context=access)["job"]
            if job["status"] == "completed":
                break
            time.sleep(0.02)
        assert job["status"] == "completed"
    finally:
        assert stop_host_workers()

    reopened = DatasetRagApplicationService(rebuild_workers_enabled=False)
    receipt = reopened.get_rebuild_job("stock", job_id, access_context=access)["job"]
    assert receipt["status"] == "completed"
    assert receipt["attempt_count"] == 1


@pytest.fixture
def verified_inline_ingest(tmp_path, monkeypatch, trusted_actor, local_tools):
    from app.application import dataset_rag_app_service as service_module
    from app.application.agent_orchestrator import AgentOrchestrator, InMemoryAgentRunRepository
    from app.application.workflow.workflow_types import PlanGraph, WorkflowNode

    actor = trusted_actor(role="knowledge-writer", permissions=["dataset.read", "dataset.write"])
    service = DatasetRagApplicationService(
        storage_path=tmp_path / "verified-documents.json",
        allowed_roots=[tmp_path],
        embedder=lambda text: [1.0],
        vector_index_backend_name="none",
        rebuild_workers_enabled=False,
    )
    monkeypatch.setattr(service_module, "_dataset_rag_app_service", service)
    monkeypatch.setenv("XCAGI_TOOL_IDEMPOTENCY_PATH", str(tmp_path / "document-claims.sqlite"))
    monkeypatch.setenv("MODEL_USAGE_LEDGER_PATH", str(tmp_path / "usage.json"))
    monkeypatch.setenv("MODEL_USAGE_WALLET_BACKEND", "audit")
    monkeypatch.delenv("MODEL_USAGE_WALLET_REQUIRED", raising=False)
    repo = InMemoryAgentRunRepository()
    orchestrator = AgentOrchestrator(repository=repo)
    plan = PlanGraph(
        plan_id="inline-proof",
        intent="dataset-ingest",
        nodes=[
            WorkflowNode(
                node_id="ingest",
                tool_id="dataset_rag",
                action="ingest_document",
                params={
                    "dataset_id": "verified",
                    "source": "policy.txt",
                    "text": "Approved inline policy. Human review is required. Evidence remains tenant scoped.",
                    "chunk_strategy": "fixed",
                    "chunk_size": 35,
                    "chunk_overlap": 5,
                },
            )
        ],
    )
    run = orchestrator.start_run_from_plan(
        user_id=str(actor.user_id),
        message="Store approved policy",
        plan=plan,
        runtime_context=actor.context,
    )
    assert run.status == "waiting_user"
    run = orchestrator.continue_run(
        run.run_id, approved_by=str(actor.user_id), runtime_context=actor.context
    )
    assert run is not None and run.status == "completed", run.error if run else "missing run"
    return actor, service, repo, run


def _recheck_inline(run):
    from app.application.agent_orchestrator.result_verification import verify_step_result
    from app.application.agent_orchestrator.task_background import task_execution_context

    step = run.steps[0]
    return verify_step_result(
        run=run,
        step=step,
        call=run.tool_calls[0],
        context={
            **run.metadata["runtime_context"],
            "run_id": run.run_id,
            "step_id": step.step_id,
            **task_execution_context(run, step),
        },
    )


def test_inline_ingest_verifies_committed_chunks_without_writer_initialization(
    verified_inline_ingest, monkeypatch
):
    import copy

    _actor, service, _repo, run = verified_inline_ingest
    stored = service._storage_path.read_bytes()
    original = copy.deepcopy(run.tool_calls[0].output)
    service._repository.datasets = {}
    for target, name in (
        (service, "ingest_document"),
        (service._repository, "_persist_locked"),
        (service._repository, "_load_persisted_state"),
        (service._vector, "_sync_vector_index_locked"),
    ):
        monkeypatch.setattr(
            target, name, lambda *args, **kwargs: pytest.fail("readback must not run writers")
        )
    report = _recheck_inline(run)
    assert report["accepted"] is True
    evidence = report["checks"][0]["evidence"]
    assert evidence["scope"] == "current_inline_document_storage"
    assert evidence["vector_index_verified"] is False and evidence["chunk_count"] > 1
    assert service._storage_path.read_bytes() == stored
    assert run.tool_calls[0].output == original and len(run.tool_calls) == 1


@pytest.mark.parametrize(
    "change",
    [
        "tenant",
        "version",
        "chunk_text",
        "missing_chunk",
        "source_hash",
        "read_permission",
        "store_path",
        "missing_claim",
        "file_corruption",
        "store_capacity",
    ],
)
def test_inline_ingest_rejects_changed_or_unavailable_evidence(
    verified_inline_ingest, monkeypatch, tmp_path, change
):
    import copy
    import json
    import os
    import sqlite3

    actor, service, _repo, run = verified_inline_ingest
    original = copy.deepcopy(run.tool_calls[0].output)
    if change == "read_permission":
        from app.db.models.permission import Role

        with actor.factory.begin() as db:
            role = db.query(Role).filter_by(name="knowledge-writer").one()
            role.permissions = [
                permission for permission in role.permissions if permission.code != "dataset.read"
            ]
    elif change == "missing_claim":
        with sqlite3.connect(os.environ["XCAGI_TOOL_IDEMPOTENCY_PATH"]) as db:
            db.execute("delete from tool_idempotency")
    elif change == "store_path":
        copied = tmp_path / "another-store.json"
        copied.write_bytes(service._storage_path.read_bytes())
        monkeypatch.setattr(service._repository, "storage_path", copied)
    elif change == "file_corruption":
        service._storage_path.write_bytes(b"not a committed JSON document")
    elif change == "store_capacity":
        from app.application.dataset_rag import store_identity

        monkeypatch.setattr(
            store_identity, "MAX_STORE_BYTES", service._storage_path.stat().st_size - 1
        )
    else:
        stored = json.loads(service._storage_path.read_text())
        dataset = stored["datasets"]["verified"]
        document = dataset["documents"][original["document"]["document_id"]]
        if change == "tenant":
            document["tenant_id"] = "another-tenant"
        elif change == "version":
            document["version"] += 1
        elif change == "source_hash":
            document["metadata"]["document_content_hash"] = "0" * 64
        elif change == "chunk_text":
            dataset["chunks"][0]["text"] = "forged policy"
        else:
            dataset["chunks"].pop()
        service._storage_path.write_text(json.dumps(stored))
    report = _recheck_inline(run)
    assert report["accepted"] is False, report
    if change == "store_capacity":
        assert report["status"] == "inconclusive", report
        assert report["code"] == "result_source_unavailable", report
    assert run.tool_calls[0].output == original and len(run.tool_calls) == 1


def test_inline_ingest_rejects_forged_success_borrowing_an_old_document(verified_inline_ingest):
    import copy
    from unittest.mock import MagicMock

    from app.application.agent_orchestrator import AgentOrchestrator
    from app.application.workflow.workflow_types import plan_from_dict

    actor, _service, repo, original = verified_inline_ingest
    executor = MagicMock()
    executor.execute_with_deadline.return_value = {
        **copy.deepcopy(original.tool_calls[0].output),
        "verification": {"verified": True},
    }
    orchestrator = AgentOrchestrator(repository=repo, tool_executor=executor)
    plan = plan_from_dict(original.metadata["plan"])
    run = orchestrator.start_run_from_plan(
        user_id=str(actor.user_id),
        message="forged new request",
        plan=plan,
        runtime_context=actor.context,
    )
    run = orchestrator.continue_run(
        run.run_id, approved_by=str(actor.user_id), runtime_context=actor.context
    )
    assert run.status == "blocked"
    assert run.tool_calls[0].metadata["verification"]["code"] == "result_receipt_unavailable"


@pytest.mark.parametrize(
    "change", [None, "old_document", "old_chunk", "new_chunk", "missing_baseline",
               "file_outer_whitespace", "file_chunk_whitespace"]
)
def test_rollback_verifies_the_original_target_and_new_document_without_replay(
    verified_inline_ingest, monkeypatch, change
):
    import copy
    import json

    from app.application.agent_orchestrator import AgentOrchestrator
    from app.application.workflow.workflow_types import PlanGraph, WorkflowNode

    actor, service, repo, initial = verified_inline_ingest
    original_id = initial.tool_calls[0].output["document"]["document_id"]
    target_version = "1"
    if change in {"file_outer_whitespace", "file_chunk_whitespace"}:
        from app.infrastructure.auth.agent_mod_scope import agent_dataset_access_context

        path = service._storage_path.parent / "policy.txt"
        path.write_bytes(b"  Approved file policy.\n\t")
        seeded = service.ingest_document(
            dataset_id="verified", source="policy.txt", file_path=str(path),
            chunk_strategy="fixed", access_context=agent_dataset_access_context(actor.context),
        )
        assert seeded["success"], seeded
        original_id = seeded["document"]["document_id"]
        target_version = str(seeded["document"]["version"])
    orchestrator = AgentOrchestrator(repository=repo)
    run = orchestrator.start_run_from_plan(
        user_id=str(actor.user_id),
        message="Restore approved original policy",
        runtime_context=actor.context,
        plan=PlanGraph(
            plan_id="rollback-proof",
            intent="dataset-rollback",
            nodes=[
                WorkflowNode(
                    node_id="rollback",
                    tool_id="dataset_rag",
                    action="rollback_version",
                    params={
                        "dataset_id": "verified",
                        "source": "policy.txt",
                        "target_version": target_version,
                    },
                )
            ],
        ),
    )
    assert run.status == "waiting_user"
    run = orchestrator.continue_run(
        run.run_id, approved_by=str(actor.user_id), runtime_context=actor.context
    )
    assert run.status == "completed", run.error
    original = copy.deepcopy(run.tool_calls[0].output)
    assert original["rolled_back_from"]["document_id"] == original_id
    monkeypatch.setattr(
        service,
        "rollback_document_version",
        lambda **kwargs: pytest.fail("verification cannot roll back again"),
    )
    if change == "missing_baseline":
        # A host contract produced before target-baseline support has no proof
        # of which version existed before the write, even with a real receipt.
        from app.application.agent_orchestrator.business_action_ledger import canonical_hash

        contract = run.tool_calls[0].metadata["verification_contract"]
        contract.pop("rollback_target")
        contract["contract_sha256"] = canonical_hash(
            {key: value for key, value in contract.items() if key != "contract_sha256"}
        )
    elif change and change != "file_outer_whitespace":
        raw = json.loads(service._storage_path.read_text())
        dataset = raw["datasets"]["verified"]
        if change == "old_document":
            dataset["documents"][original_id]["metadata"]["document_content_hash"] = "0" * 64
        else:
            target = original_id if change == "old_chunk" else original["document"]["document_id"]
            changed_chunk = next(
                chunk for chunk in dataset["chunks"] if chunk["metadata"]["document_id"] == target
            )
            if change == "file_chunk_whitespace":
                # Preserve the trimmed text and length, but alter exact source bytes.
                assert changed_chunk["text"].startswith("  ")
                changed_chunk["text"] = "\t" + changed_chunk["text"][1:]
            else:
                changed_chunk["text"] = "changed"
        service._storage_path.write_text(json.dumps(raw))
    report = _recheck_inline(run)
    accepted = change in {None, "file_outer_whitespace"}
    assert report["accepted"] is accepted
    if accepted:
        evidence = report["checks"][0]["evidence"]
        assert evidence["scope"] == "current_rollback_document_storage"
        assert evidence["target_document_id"] == original_id
        assert evidence["vector_index_verified"] is False
    assert run.tool_calls[0].output == original and len(run.tool_calls) == 1


def _overlapping_ingests(tmp_path, *, slow_request, concurrent_request):
    started, release = Event(), Event()
    storage = tmp_path / "shared-datasets.json"

    def delayed_embedding(text):
        started.set()
        assert release.wait(5), "test writer was not released"
        return [float(len(text)), 1.0]

    slow = DatasetRagApplicationService(
        storage_path=storage,
        embedder=delayed_embedding,
        rebuild_workers_enabled=False,
        vector_index_backend_name="none",
    )
    concurrent = DatasetRagApplicationService(
        storage_path=storage,
        embedder=lambda text: [float(len(text)), 1.0],
        rebuild_workers_enabled=False,
        vector_index_backend_name="none",
    )
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(
            slow.ingest_document,
            dataset_id="shared",
            source="policy.md",
            chunk_strategy="fixed",
            **slow_request,
        )
        assert started.wait(5), "slow writer never reached embedding"
        try:
            first = concurrent.ingest_document(
                dataset_id="shared",
                source="policy.md",
                chunk_strategy="fixed",
                **concurrent_request,
            )
        finally:
            release.set()
        second = pending.result(timeout=5)

    reloaded = DatasetRagApplicationService(
        storage_path=storage,
        embedder=lambda text: [float(len(text)), 1.0],
        rebuild_workers_enabled=False,
        vector_index_backend_name="none",
    )
    return first, second, reloaded.status("shared")


@pytest.mark.parametrize("same_content", [False, True])
def test_ingest_reloads_the_dataset_after_a_concurrent_embedding_window(tmp_path, same_content):
    first, second, status = _overlapping_ingests(
        tmp_path,
        slow_request={"text": "same content" if same_content else "slower writer"},
        concurrent_request={"text": "same content" if same_content else "first commit"},
    )
    assert first["success"] is True and second["success"] is True
    assert first["document"]["version"] == 1
    assert second["document"]["version"] == 2
    assert first["document"]["document_id"] != second["document"]["document_id"]
    assert status["document_count"] == 2
    assert {document["version"] for document in status["documents"]} == {1, 2}


def test_ingest_compare_and_swap_observes_the_concurrent_commit(tmp_path):
    first, second, status = _overlapping_ingests(
        tmp_path,
        slow_request={"text": "stale writer", "expected_source_version": 0},
        concurrent_request={"text": "committed writer"},
    )
    assert first["success"] is True
    assert second == {"success": False, "error_code": "dataset_source_version_conflict"}
    assert status["documents"] == [first["document"]]


def test_concurrent_explicit_id_cannot_replace_another_tenants_document(tmp_path):
    first, second, status = _overlapping_ingests(
        tmp_path,
        slow_request={
            "text": "tenant one",
            "document_id": "shared-id",
            "tenant_id": "one",
            "access_context": {"tenant_id": "one", "is_admin": True},
        },
        concurrent_request={
            "text": "tenant two",
            "document_id": "shared-id",
            "tenant_id": "two",
        },
    )
    assert first["success"] is True
    assert second == {"success": False, "error_code": "dataset_document_conflict"}
    assert status["documents"] == [first["document"]]


@pytest.mark.parametrize("identity", [{"document_id": "actual-document"}, {"version": 2}])
def test_document_metadata_cannot_break_chunk_ownership_and_deletion(tmp_path, identity):
    service = DatasetRagApplicationService(
        storage_path=tmp_path / "identity.json",
        embedder=lambda text: [1.0],
        vector_index_backend_name="none",
        rebuild_workers_enabled=False,
    )
    ingested = service.ingest_document(
        dataset_id="ds",
        text="evidence that must disappear when its document is deleted",
        metadata={"document_id": "forged-owner"},
        chunk_strategy="fixed",
        **identity,
    )
    assert ingested["success"] is True
    document_id = ingested["document"]["document_id"]
    deleted = service.delete_document("ds", document_id)
    assert deleted["success"] is True
    assert deleted["deleted_chunks"] == ingested["chunk_count"]
    assert service.query(dataset_id="ds", query="evidence")["chunks"] == []
    assert service.status("ds")["chunk_count"] == 0


def test_document_and_retrieval_components_use_injected_ports_without_application_service(tmp_path):
    repository = DatasetRepository(
        tmp_path / "independent.json", prepare_loaded_state=_renumber_chunks
    )
    vector = VectorIndexService(backend=None, embedder=None)
    parser = DocumentParser(
        chunker=SemanticChunker(embedder=None),
        allowed_roots=[tmp_path],
        default_roots=lambda: [],
    )
    lifecycle = DocumentLifecycle(
        repository=repository, parser=parser, vector=vector, renumber=_renumber_chunks
    )
    for tenant, content in [
        ("one", "old policy"),
        ("two", "foreign policy"),
        ("one", "new policy"),
    ]:
        result = lifecycle.ingest_document(
            dataset_id="ds",
            source="policy.md",
            tenant_id=tenant,
            text=content,
            chunk_strategy="fixed",
        )
        assert result["success"] is True

    indexed = []
    calls = []

    class Retriever:
        def index(self, chunks):
            indexed.extend(chunks)

        def retrieve(self, query):
            calls.append(query)
            return indexed

    def factory(*, embedder, top_k):
        assert embedder is None
        assert top_k == 3
        return Retriever()

    retrieval = DatasetRetrieval(repository=repository, vector=vector, retriever_factory=factory)
    result = retrieval.query(
        dataset_id="ds",
        query="policy",
        version="latest",
        top_k=3,
        access_context={"tenant_id": "one", "permissions": ["dataset.read"]},
    )
    assert calls == ["policy"]
    assert [chunk.text for chunk in indexed] == ["new policy"]
    assert result["chunks"][0]["metadata"]["tenant_id"] == "one"
    assert result["chunks"][0]["metadata"]["document_version"] == 2


def test_unembedded_sqlite_projection_does_not_rebuild_on_unrelated_snapshot_change(
    tmp_path, monkeypatch
):
    def open_service():
        return DatasetRagApplicationService(
            storage_path=tmp_path / "knowledge.json",
            embedder=lambda text: [],
            vector_index_backend_name="sqlite",
            vector_index_path=tmp_path / "knowledge.sqlite",
            rebuild_workers_enabled=False,
        )

    service = open_service()
    receipt = service.ingest_document(
        dataset_id="original", text="Original inventory policy", chunk_strategy="fixed"
    )
    assert receipt["success"]
    assert receipt["document_persisted"]
    assert receipt["vector_backend_sync_status"] == "synced"

    peer = open_service()
    assert peer.ingest_document(
        dataset_id="unrelated", text="Unrelated policy", chunk_strategy="fixed"
    )["success"]

    backend = service._vector.backend
    original_replace = backend.replace_dataset
    writes = []

    def record_replace(dataset_id, chunks):
        writes.append(dataset_id)
        return original_replace(dataset_id, chunks)

    monkeypatch.setattr(backend, "replace_dataset", record_replace)
    status = service.status("original")
    assert status["chunk_count"] > 0
    assert status["index"]["embedding_count"] == 0
    assert status["index"]["vector_backend_chunk_count"] == status["chunk_count"]
    assert "original" not in writes


@pytest.mark.parametrize("fault", ["write_count", "readback_count"])
def test_document_receipt_distinguishes_durable_source_from_unverified_projection(
    tmp_path, monkeypatch, fault
):
    def open_service():
        return DatasetRagApplicationService(
            storage_path=tmp_path / "knowledge.json",
            embedder=lambda text: [1.0],
            vector_index_backend_name="sqlite",
            vector_index_path=tmp_path / "knowledge.sqlite",
            rebuild_workers_enabled=False,
        )

    service = open_service()
    backend = service._vector.backend
    if fault == "write_count":
        original_replace = backend.replace_dataset

        def wrong_count(dataset_id, chunks):
            return original_replace(dataset_id, chunks) - 1

        monkeypatch.setattr(backend, "replace_dataset", wrong_count)
    else:
        original_status = backend.status

        def wrong_status(dataset_id=""):
            status = original_status(dataset_id)
            if status.get("index_exists"):
                status["chunk_count"] -= 1
            return status

        monkeypatch.setattr(backend, "status", wrong_status)

    receipt = service.ingest_document(
        dataset_id="stock", text="Original inventory policy", chunk_strategy="fixed"
    )
    assert receipt["success"] is True
    assert receipt["document_persisted"] is True
    assert receipt["vector_backend_sync_status"] == "failed"
    document_id = receipt["document"]["document_id"]
    committed = service._repository.read_committed_dataset("stock")
    assert document_id in committed["documents"]
    assert committed["index"]["vector_backend_sync_status"] == "failed"
    assert not committed["index"]["vector_backend_source_digest"]
    assert committed["index"]["vector_backend_synced_chunks"] == 0
    result = service.query(dataset_id="stock", query="inventory policy")
    assert result["success"]
    assert result["vector_backend_used"] is False
    assert any("Original inventory policy" in hit["text"] for hit in result["chunks"])

    reopened = open_service()
    status = reopened.status("stock")
    assert status["document_count"] == 1
    assert status["index"]["vector_backend_sync_status"] == "synced"
    assert status["index"]["vector_backend_chunk_count"] == status["chunk_count"]

@pytest.mark.parametrize("disabled", ["none", "first", "all", "empty"])
def test_vector_source_digest_matches_persisted_json_bytes(disabled, monkeypatch):
    import hashlib
    import json

    from app.application.dataset_rag import vector_index
    from app.application.dataset_rag.models import (
        DatasetDocument,
        _DatasetState,
        chunk_key,
        enabled_chunks,
    )
    from app.infrastructure.rag import RetrievedChunk

    chunks = [
        RetrievedChunk(
            text=f"库存 📦 {index}",
            source="policy.md",
            score=0.0,
            chunk_index=index,
            char_start=index * 20,
            char_end=index * 20 + 8,
            source_url="https://example.com/policy",
            page=index + 1,
            metadata={
                "document_id": "doc",
                "document_version": 2,
                "tenant_id": "tenant",
                "_embedding": [0.1, -0.0, 1.25],
                "_embedding_fingerprint": "model:3",
                "nested": {"z": [None, True], "a": "中文"},
            },
        )
        for index in range(3)
    ]
    doc = DatasetDocument("doc", "policy.md", "markdown", 24, len(chunks))
    if disabled == "first":
        doc.disabled_chunk_keys = frozenset({chunk_key(chunks[0])})
    elif disabled == "all":
        doc.disabled_chunk_keys = frozenset(chunk_key(chunk) for chunk in chunks)
    state = _DatasetState("kb", documents={"doc": doc}, chunks=[] if disabled == "empty" else chunks)
    enabled = enabled_chunks(state)
    old_rows = [
        {
            "text": chunk.text,
            "source": chunk.source,
            "chunk_index": chunk.chunk_index,
            "char_start": chunk.char_start,
            "char_end": chunk.char_end,
            "source_url": chunk.source_url,
            "page": chunk.page,
            "metadata": chunk.metadata,
        }
        for chunk in enabled
    ]
    expected = hashlib.sha256(
        json.dumps(old_rows, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    dumps = json.dumps
    projected = []

    def track_rows(value, *args, **kwargs):
        if isinstance(value, dict) and "chunk_index" in value:
            projected.append(value["chunk_index"])
        assert not (
            isinstance(value, list)
            and value
            and isinstance(value[0], dict)
            and "chunk_index" in value[0]
        ), "must not materialize the full projection"
        return dumps(value, *args, **kwargs)

    monkeypatch.setattr(vector_index.json, "dumps", track_rows)
    assert vector_index._chunks_source_digest(state) == expected
    assert projected == [chunk.chunk_index for chunk in enabled]
    if enabled:
        enabled[0].metadata["tenant_id"] = "changed"
        assert vector_index._chunks_source_digest(state) != expected
        enabled[0].metadata["invalid"] = object()
        with pytest.raises(TypeError):
            vector_index._chunks_source_digest(state)

