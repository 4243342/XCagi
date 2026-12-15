"""文档分块预览/命中测试：分页、ACL 与路由参数。"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.application.dataset_rag.models import DatasetAccessContext
from app.application.dataset_rag_app_service import DatasetRagApplicationService

_TEXT = "分块预览内容：" + "权限与退款规则说明。" * 30


def _service(tmp_path) -> DatasetRagApplicationService:
    return DatasetRagApplicationService(
        storage_path=tmp_path / "datasets.json",
        embedder=lambda text: [float(len(text)), 1.0],
        rebuild_workers_enabled=False,
        vector_index_backend_name="none",
    )


def _ctx(actor: str = "alice", *, tenant: str = "t1", admin: bool = False) -> DatasetAccessContext:
    return DatasetAccessContext(
        actor_id=actor,
        tenant_id=tenant,
        permissions=frozenset({"dataset.read", "dataset.write"}),
        is_admin=admin,
    )


def _ingest(
    service: DatasetRagApplicationService, *, metadata=None, ctx=None, source="preview.md", text=_TEXT
) -> str:
    result = service.ingest_document(
        dataset_id="kb",
        source=source,
        text=text,
        tenant_id="t1",
        chunk_strategy="fixed",
        chunk_size=50,
        chunk_overlap=0,
        metadata=metadata or {},
        access_context=ctx or _ctx(),
    )
    assert result["success"] is True
    return result["document"]["document_id"]


def test_ingest_receipt_counts_only_target_document_vectors(tmp_path) -> None:
    service = DatasetRagApplicationService(
        storage_path=tmp_path / "datasets.json",
        embedder=lambda text: [] if "new content" in text else [1.0, 2.0],
        rebuild_workers_enabled=False,
        vector_index_backend_name="none",
    )
    old = service.ingest_document(
        dataset_id="kb", source="old.md", text="old content",
        tenant_id="t1", access_context=_ctx(),
    )
    new = service.ingest_document(
        dataset_id="kb", source="new.md", text="new content",
        tenant_id="t1", access_context=_ctx(),
    )
    assert old["success"] and new["success"]
    assert old["document_embedding_count"] > 0
    assert new["document"]["chunk_count"] > 0
    assert new["document_embedding_count"] == 0
    assert new["document_persisted"] is True


@pytest.mark.parametrize(
    "invalid_vector",
    [[10**400], ["NaN"], ["Infinity"], ["-Infinity"], ["1e400"], [1.0, "NaN"]],
    ids=["overflow", "nan", "positive-inf", "negative-inf", "float-overflow", "mixed"],
)
def test_ingest_receipt_invalid_vector_preserves_committed_document(
    tmp_path, monkeypatch, invalid_vector
) -> None:
    from app.application.dataset_rag import vector_index

    service = _service(tmp_path)
    kwargs = {
        "dataset_id": "kb",
        "document_id": "receipt-overflow-document",
        "source": "receipt.md",
        "text": "receipt overflow",
        "tenant_id": "t1",
        "idempotency_key": "receipt-overflow",
        "access_context": _ctx(),
    }
    parse = vector_index._embedding_from_metadata
    with monkeypatch.context() as patch:
        patch.setattr(
            vector_index, "_embedding_from_metadata",
            lambda metadata: parse({**metadata, "_embedding": invalid_vector}),
        )
        first = service.ingest_document(**kwargs)
        retry = service.ingest_document(**kwargs)
    assert first["success"] and first["document_persisted"]
    assert retry["success"] and retry["document_persisted"]
    assert first["document_embedding_count"] is None
    assert retry["document_embedding_count"] is None
    assert first["document"] == retry["document"]
    restored = _service(tmp_path).ingest_document(**kwargs)
    assert restored["document"] == first["document"]
    assert restored["document_embedding_count"] > 0



@pytest.mark.parametrize(
    "invalid_vector",
    [
        [10**400],
        ["NaN"],
        ["Infinity"],
        ["-Infinity"],
        ["1e400"],
        [1.0, "NaN"],
        [float("nan")],
        [float("inf")],
    ],
    ids=[
        "overflow",
        "nan",
        "positive-inf",
        "negative-inf",
        "float-overflow",
        "mixed",
        "native-nan",
        "native-inf",
    ],
)
def test_generated_invalid_embedding_is_not_stored_as_metadata(invalid_vector) -> None:
    from app.application.dataset_rag.vector_index import _embedding_metadata

    assert _embedding_metadata(lambda _: invalid_vector, "sample") == {}


@pytest.mark.parametrize("vector", [[0.0, 1.0], [2], ["0.5", "-2.0"]])
def test_generated_finite_embedding_preserves_numeric_values(vector) -> None:
    from app.application.dataset_rag.vector_index import _embedding_metadata

    assert _embedding_metadata(lambda _: vector, "sample")["_embedding"] == [
        float(value) for value in vector
    ]


@pytest.mark.parametrize(
    ("metadata", "expected"),
    [
        ({"_embedding": []}, 0),
        ({"_embedding": [10**400]}, 0),
        ({"_embedding": ["NaN"]}, 0),
        ({"_embedding": ["Infinity"]}, 0),
        ({"_embedding": ["-Infinity"]}, 0),
        ({"_embedding": ["1e400"]}, 0),
        ({"_embedding": [1.0, "NaN"]}, 0),
        ({"_embedding": ["invalid"]}, 0),
        ({"_embedding": [0.0, 1.0]}, 1),
        ({"_embedding": ["0.5", "-2.0"]}, 1),
        ({}, 0),
        ({"_embedding": "not-a-list"}, 0),
        (None, 0),
    ],
)
def test_index_metadata_counts_only_valid_embeddings(metadata, expected) -> None:
    from copy import deepcopy
    from types import SimpleNamespace

    from app.application.dataset_rag.vector_index import VectorIndexService

    state = SimpleNamespace(
        dataset_id="kb",
        chunks=[SimpleNamespace(metadata=metadata)],
        documents=[],
        index={},
    )
    before = deepcopy(state.chunks)
    VectorIndexService(backend=None, embedder=None)._refresh_index_metadata(state)
    assert state.index["embedding_count"] == expected
    assert state.index["embedding_persisted"] is bool(expected)
    assert state.chunks == before


def test_index_metadata_mixed_embeddings_preserves_original_chunks() -> None:
    from copy import deepcopy
    from types import SimpleNamespace

    from app.application.dataset_rag.vector_index import VectorIndexService

    state = SimpleNamespace(
        dataset_id="kb",
        chunks=[
            SimpleNamespace(metadata={"_embedding": vector, "tenant_id": "t1"})
            for vector in ([1, 2], ["NaN"], [], [10**400])
        ],
        documents=[],
        index={},
    )
    before = deepcopy(state.chunks)
    VectorIndexService(backend=None, embedder=None)._refresh_index_metadata(state)
    assert state.index["embedding_count"] == 1
    assert state.index["embedding_persisted"] is True
    assert state.chunks == before


def test_chunks_are_paginated_in_document_order(tmp_path) -> None:
    service = _service(tmp_path)
    document_id = _ingest(service)

    first = service.document_chunks("kb", document_id, offset=0, limit=2, access_context=_ctx())
    second = service.document_chunks("kb", document_id, offset=2, limit=2, access_context=_ctx())

    assert first["success"] is True
    assert first["total"] > 4
    assert [row["chunk_index"] for row in first["chunks"]] == [0, 1]
    assert [row["chunk_index"] for row in second["chunks"]] == [2, 3]
    assert first["document"]["document_id"] == document_id


def test_missing_document_or_other_tenant_is_not_found(tmp_path) -> None:
    service = _service(tmp_path)
    document_id = _ingest(service)

    missing = service.document_chunks("kb", "doc_missing", access_context=_ctx())
    other_tenant = service.document_chunks("kb", document_id, access_context=_ctx(tenant="t2"))

    assert missing["error_code"] == "dataset_document_not_found"
    assert other_tenant["error_code"] == "dataset_document_not_found"


def test_acl_restricted_chunks_hidden_from_other_actors(tmp_path) -> None:
    service = _service(tmp_path)
    document_id = _ingest(service, metadata={"acl": {"allow_actors": ["alice"]}}, ctx=_ctx("alice"))

    allowed = service.document_chunks("kb", document_id, access_context=_ctx("alice"))
    denied = service.document_chunks("kb", document_id, access_context=_ctx("bob"))
    admin = service.document_chunks("kb", document_id, access_context=_ctx("root", admin=True))

    assert allowed["success"] is True and allowed["chunks"]
    assert denied["error_code"] == "dataset_document_not_found"
    assert admin["success"] is True and admin["chunks"]


@pytest.mark.parametrize(
    ("document_id_override", "actor", "tenant"),
    [("doc_missing", "alice", "t1"), (None, "alice", "t2"), (None, "bob", "t1")],
)
def test_denied_preview_does_not_iterate_chunks(
    tmp_path, monkeypatch, document_id_override, actor, tenant
) -> None:
    service = _service(tmp_path)
    document_id = _ingest(service, metadata={"acl": {"allow_actors": ["alice"]}})

    class UnreadableChunks(list):
        def __iter__(self):
            raise AssertionError("denied preview must not iterate dataset chunks")

    # Exercise the production preview method without a persistence refresh
    # interfering with the deliberately unreadable in-memory chunk collection.
    from threading import RLock
    from types import SimpleNamespace

    state = service._repository.datasets["kb"]
    monkeypatch.setattr(state, "chunks", UnreadableChunks())
    monkeypatch.setattr(
        service._retrieval, "_repository", SimpleNamespace(lock=RLock(), datasets={"kb": state})
    )
    result = service.document_chunks(
        "kb", document_id_override or document_id, access_context=_ctx(actor, tenant=tenant)
    )
    assert result["error_code"] == "dataset_document_not_found"
    assert result["document"] is None and result["chunks"] == [] and result["total"] == 0


def test_preview_ignores_unrelated_document_chunks(tmp_path) -> None:
    service = _service(tmp_path)
    document_id = _ingest(service)
    first = service.document_chunks("kb", document_id, offset=0, limit=2, access_context=_ctx())
    second = service.document_chunks("kb", document_id, offset=2, limit=2, access_context=_ctx())
    other = _ingest(service, source="other.md", text="另一个文档。")
    assert other != document_id
    assert service.document_chunks(
        "kb", document_id, offset=0, limit=2, access_context=_ctx()
    ) == first
    assert service.document_chunks(
        "kb", document_id, offset=2, limit=2, access_context=_ctx()
    ) == second


def test_authorized_preview_uses_only_the_current_document_group(tmp_path, monkeypatch) -> None:
    service = _service(tmp_path)
    document_id = _ingest(service)
    state = service._repository.datasets["kb"]
    original = service.document_chunks("kb", document_id, access_context=_ctx())

    class NoFullScan(list):
        def __iter__(self):
            raise AssertionError("preview scanned the entire dataset")

    monkeypatch.setattr(state, "chunks", NoFullScan(state.chunks))
    assert service.document_chunks("kb", document_id, access_context=_ctx()) == original


def test_another_writer_revokes_then_deletes_a_previously_previewed_document(tmp_path) -> None:
    from concurrent.futures import ThreadPoolExecutor

    reader = _service(tmp_path)
    document_id = _ingest(reader)
    writer = _service(tmp_path)
    assert reader.document_chunks("kb", document_id, access_context=_ctx("bob"))["chunks"]
    with ThreadPoolExecutor(max_workers=1) as pool:
        revoked = pool.submit(
            writer.update_document_acl, "kb", document_id,
            acl={"allow_actors": ["alice"]}, access_context=_ctx(),
        ).result()
        assert revoked["success"]
        assert reader.document_chunks("kb", document_id, access_context=_ctx("bob"))[
            "error_code"
        ] == "dataset_document_not_found"
        assert reader.document_chunks("kb", document_id, access_context=_ctx())["chunks"]
        assert pool.submit(writer.delete_document, "kb", document_id, access_context=_ctx()).result()[
            "success"
        ]
    assert reader.document_chunks("kb", document_id, access_context=_ctx())[
        "error_code"
    ] == "dataset_document_not_found"


def test_route_passes_pagination_to_views() -> None:
    from app.fastapi_routes.knowledge.view_routes import DatasetViewRoutes

    seen: dict = {}
    views = type(
        "Views",
        (),
        {
            "document_chunks": lambda self, dataset_id, document_id, request, **kwargs: (
                seen.update(
                    {
                        "dataset_id": dataset_id,
                        "document_id": document_id,
                        "kwargs": kwargs,
                    }
                )
                or {"success": True}
            )
        },
    )()
    routes = DatasetViewRoutes(views=lambda: views)
    app = FastAPI()
    app.include_router(routes.router)
    client = TestClient(app)

    response = client.get("/datasets/kb/documents/doc_1/chunks?offset=4&limit=10")

    assert response.status_code == 200
    assert seen == {
        "dataset_id": "kb",
        "document_id": "doc_1",
        "kwargs": {"offset": 4, "limit": 10},
    }


@pytest.mark.parametrize("query", ["limit=0", "limit=201", "offset=-1"])
def test_route_rejects_out_of_range(query: str) -> None:
    from app.fastapi_routes.knowledge.view_routes import DatasetViewRoutes

    views = type("Views", (), {"document_chunks": lambda *_a, **_k: {"success": True}})()
    app = FastAPI()
    app.include_router(DatasetViewRoutes(views=lambda: views).router)
    client = TestClient(app)

    assert client.get(f"/datasets/kb/documents/doc_1/chunks?{query}").status_code == 422


@pytest.mark.parametrize("generated", [[], [1.0, 2.0]])
def test_ingest_chunk_source_and_embedding_authority(tmp_path, generated) -> None:
    from app.application.dataset_rag.retrieval_policy import _filter_chunks

    class Embedder:
        embedding_fingerprint = "trusted-model"

        def __call__(self, text: str) -> list[float]:
            return generated.copy()

    def service():
        return DatasetRagApplicationService(
            storage_path=tmp_path / "authority.json",
            embedder=Embedder(),
            rebuild_workers_enabled=False,
            vector_index_backend_name="none",
        )

    svc = service()
    common = {
        "dataset_id": "kb",
        "tenant_id": "t1",
        "access_context": _ctx(),
        "chunk_strategy": "fixed",
    }
    old = svc.ingest_document(
        **common, source="policy", text="old policy", version=1
    )
    notes = svc.ingest_document(
        **common, source="notes", text="independent notes", version=1
    )
    kwargs = {
        **common,
        "source": "policy",
        "text": "current policy",
        "version": 2,
        "document_id": "current-policy",
        "idempotency_key": "authority-retry",
        "metadata": {
            "source": "notes",
            "dataset_id": "different-dataset",
            "_embedding": [9.0],
            "_embedding_fingerprint": "caller-model",
            "parser": "local-parser",
            "tag": "legal",
        },
    }
    current = svc.ingest_document(**kwargs)
    assert old["success"] and notes["success"] and current["success"]
    assert current["document_embedding_count"] == bool(generated)
    assert current["document"]["metadata"]["source"] == "policy"
    assert current["document"]["metadata"]["dataset_id"] == "kb"
    assert "_embedding" not in current["document"]["metadata"]
    assert "_embedding_fingerprint" not in current["document"]["metadata"]
    assert svc.ingest_document(**kwargs)["document"] == current["document"]

    reloaded = service()
    chunks = reloaded._repository.datasets["kb"].chunks
    latest = _filter_chunks(chunks, tenant_id="t1", version="latest", metadata_filter={})
    assert {chunk.metadata["document_id"] for chunk in latest} == {
        notes["document"]["document_id"],
        current["document"]["document_id"],
    }
    (chunk,) = [item for item in chunks if item.metadata["document_id"] == "current-policy"]
    assert chunk.source == chunk.metadata["source"] == "policy"
    assert chunk.metadata["dataset_id"] == "kb"
    assert chunk.metadata["parser"] == "local-parser"
    assert chunk.metadata["tag"] == "legal"
    if generated:
        assert chunk.metadata["_embedding"] == generated
        assert chunk.metadata["_embedding_fingerprint"] == "trusted-model"
    else:
        assert "_embedding" not in chunk.metadata
        assert "_embedding_fingerprint" not in chunk.metadata


@pytest.mark.parametrize(
    ("field", "value", "expected"),
    [
        ("metadata.source", "policy", None),
        ("metadata.source", "notes", "result_document_chunks_changed"),
        ("metadata.source", "", "result_document_chunks_changed"),
        ("metadata.source", None, "result_document_chunks_changed"),
        ("metadata.source", ["policy"], "result_document_chunks_changed"),
        ("metadata.source", {}, "result_document_chunks_changed"),
        ("metadata.source", "MISSING", "result_document_chunks_changed"),
        ("source", "notes", "result_document_chunks_changed"),
        ("source_url", "notes", "result_document_chunks_changed"),
        ("metadata.tenant_id", "other", "result_document_chunks_changed"),
        ("metadata.dataset_id", "other", "result_document_chunks_changed"),
        ("metadata.document_version", 0, "result_document_chunks_changed"),
        ("text", "changed", "result_document_chunks_changed"),
    ],
)
def test_document_readback_requires_authoritative_chunk_source(
    tmp_path, field, value, expected
) -> None:
    from copy import deepcopy

    from app.application.dataset_rag.document_readback import document_content_mismatch

    service = _service(tmp_path)
    text = "policy"
    doc_id = _ingest(service, source="policy", text=text)
    snapshot = service._repository.read_committed_dataset("kb")
    assert snapshot is not None
    document = snapshot["documents"][doc_id]
    chunks = [
        chunk for chunk in snapshot["chunks"] if chunk["metadata"]["document_id"] == doc_id
    ]
    assert len(chunks) == 1
    assert document_content_mismatch(
        document, chunks, text=text, access=_ctx(), dataset_id="kb"
    ) is None
    chunks = deepcopy(chunks)
    target = chunks[0]["metadata"] if field.startswith("metadata.") else chunks[0]
    key = field.split(".")[-1]
    if value == "MISSING":
        target.pop(key)
    else:
        target[key] = value
    before = deepcopy((document, chunks))
    assert document_content_mismatch(
        document, chunks, text=text, access=_ctx(), dataset_id="kb"
    ) == expected
    assert (document, chunks) == before
