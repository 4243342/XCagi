"""Independent recall and model/version transitions, using synthetic documents."""

import json
import sqlite3
from contextlib import contextmanager

import pytest

from app.application.dataset_rag_app_service import DatasetRagApplicationService
from app.infrastructure.llm.embedding_service import EmbeddingService
from app.infrastructure.rag.dataset_vector_index import DatasetVectorPgIndex


def _service(tmp_path, embedder, *, backend_name=None):
    return DatasetRagApplicationService(
        storage_path=tmp_path / "documents.json",
        vector_index_path=tmp_path / "vectors.sqlite",
        vector_index_backend_name=backend_name,
        embedder=embedder,
        rebuild_workers_enabled=False,
    )


@pytest.mark.parametrize("mode", ["keyword", "hybrid"])
def test_keyword_recall_is_independent_of_dense_candidate_limit(tmp_path, monkeypatch, mode):
    embedded = []

    def embed(text):
        embedded.append(text)
        return [0.0, 1.0] if text.startswith("needle") else [1.0, 0.0]

    service = _service(tmp_path, embed)
    for number in range(51):
        assert service.ingest_document(
            dataset_id="catalog",
            source=f"fruit-{number}",
            text=f"ordinary fruit description {number}",
            chunk_strategy="fixed",
        )["success"]
    assert service.ingest_document(
        dataset_id="catalog", source="target", text="needle rarecode", chunk_strategy="fixed"
    )["success"]
    calls = []
    original = service._vector.backend.query

    def dense_query(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(service._vector.backend, "query", dense_query)
    embedded.clear()
    result = service.query(dataset_id="catalog", query="rarecode", top_k=3, retrieval_mode=mode)
    assert "needle rarecode" in [chunk["text"] for chunk in result["chunks"]]
    if mode == "keyword":
        empty = service.query(dataset_id="catalog", query="unmatchedtoken", retrieval_mode=mode)
        assert empty["chunks"] == []
        assert empty["answer_grounded"] is False
        assert calls == [] and embedded == [], "keyword retrieval must not depend on embeddings"


@pytest.mark.parametrize(
    "metadata_filter",
    [{"tags": ["policy"]}, {"tags": "policy"}, {"detail": {"kind": "policy"}}],
)
@pytest.mark.parametrize("mode", ["vector", "hybrid"])
def test_pg_metadata_filter_ranks_authorized_corpus(tmp_path, monkeypatch, metadata_filter, mode):
    service = _service(tmp_path, lambda text: [1.0, 0.0])
    for tenant, source, value in [
        ("t1", "target", "policy"),
        ("t1", "other", "other"),
        ("t2", "foreign", "policy"),
    ]:
        assert service.ingest_document(
            dataset_id="catalog",
            tenant_id=tenant,
            source=source,
            text=f"{source} {value} guidance",
            metadata={"tags": [value], "detail": {"kind": value}},
            chunk_strategy="fixed",
        )["success"]
    assert service._repository.datasets["catalog"].index["vector_backend_sync_status"] == "synced"
    calls, gaps = [], []

    def clipped_backend(**kwargs):
        calls.append(kwargs)
        return []  # A saturated PG window can appear empty after metadata filtering.

    monkeypatch.setattr(service._vector, "_vector_index_backend_name", lambda: "pgvector")
    monkeypatch.setattr(service._vector, "_query_vector_index_candidates", clipped_backend)
    monkeypatch.setattr(service, "_record_query_gap", lambda *args: gaps.append(args))
    result = service.query(
        dataset_id="catalog",
        tenant_id="t1",
        query="policy guidance",
        metadata_filter=metadata_filter,
        retrieval_mode=mode,
    )
    assert result["success"] and not result["vector_backend_used"]
    assert [chunk["text"] for chunk in result["chunks"]] == ["target policy guidance"]
    assert calls == [] and gaps == []


class _Embedding:
    def __init__(self, identity, vector):
        self.embedding_fingerprint = identity
        self.vector = vector
        self.calls = []

    def __call__(self, text):
        self.calls.append(text)
        return self.vector


def test_dense_candidates_do_not_match_text_against_vector_coordinates(tmp_path):
    service = _service(
        tmp_path, lambda text: [0.0, 1.0] if text.startswith("fruit") else [1.0, 0.0]
    )
    service.ingest_document(
        dataset_id="catalog", source="fruit", text="fruit number 0", chunk_strategy="fixed"
    )
    result = service.query(dataset_id="catalog", query="unmatchedtoken", retrieval_mode="vector")
    assert result["chunks"] == []


@pytest.mark.parametrize("replacement", [[0.0, 1.0], []])
def test_restart_rebuilds_same_dimension_model_change(tmp_path, replacement):
    original = _Embedding("synthetic-model-v1", [1.0, 0.0])
    service = _service(tmp_path, original)
    assert service.ingest_document(
        dataset_id="catalog", source="fruit", text="apple description", chunk_strategy="fixed"
    )["success"]
    changed = _Embedding("synthetic-model-v2", replacement)
    reloaded = _service(tmp_path, changed)
    chunks = reloaded._repository.datasets["catalog"].chunks
    assert all((chunk.metadata or {}).get("_embedding", []) == replacement for chunk in chunks)
    assert "apple description" in changed.calls
    if replacement:
        persisted = json.loads((tmp_path / "documents.json").read_text())
        assert (
            persisted["datasets"]["catalog"]["chunks"][0]["metadata"]["_embedding_fingerprint"]
            == "synthetic-model-v2"
        )
        changed.calls.clear()
        _service(tmp_path, changed)
        assert "apple description" not in changed.calls


def test_embedding_identity_tracks_model_revision_not_credentials(monkeypatch):
    monkeypatch.setenv("FHD_EMBEDDING_REMOTE_URL", "https://example.invalid/embeddings")
    monkeypatch.setenv("FHD_EMBEDDING_REMOTE_MODEL", "fruit-model-v1")
    original = EmbeddingService(mode="remote")
    monkeypatch.setenv("FHD_EMBEDDING_REMOTE_API_KEY", "synthetic-key")
    assert EmbeddingService(mode="remote").embedding_fingerprint == original.embedding_fingerprint
    monkeypatch.setenv("FHD_EMBEDDING_REMOTE_MODEL", "fruit-model-v2")
    changed = EmbeddingService(mode="remote")
    assert changed.embedding_fingerprint != original.embedding_fingerprint
    monkeypatch.setenv("FHD_EMBEDDING_MODEL_REVISION", "fruit-revision-2")
    assert EmbeddingService(mode="remote").embedding_fingerprint != changed.embedding_fingerprint


@pytest.mark.parametrize("backend_name", ["sqlite", "memory"])
def test_queued_rebuild_invalidates_old_model_without_loading_new_model(tmp_path, backend_name):
    query = "look up catalogue item"

    class Projection:
        def __init__(self, revision):
            self.embedding_fingerprint = revision
            self.calls = []

        def __call__(self, text):
            self.calls.append(text)
            fruit = "orchard" in text or text == query
            return [1.0, 0.0] if fruit == (self.embedding_fingerprint == "v1") else [0.0, 1.0]

    def documents(service, text=query, mode="vector", **filters):
        result = service.query(
            dataset_id="catalog", query=text, retrieval_mode=mode, top_k=10, **filters
        )
        assert result["success"]
        return [chunk["text"] for chunk in result["chunks"]]

    orchard = "catalogue product orchard citrus"
    bolt = "catalogue product steel bolt"
    fresh = "new orchard pears"
    original = _service(tmp_path, Projection("v1"), backend_name=backend_name)
    for text in (orchard, bolt):
        assert original.ingest_document(
            dataset_id="catalog", source=text, text=text, chunk_strategy="fixed"
        )["success"]
    assert documents(original) == [orchard]
    assert (
        original.start_rebuild_index(dataset_id="catalog", background=True)["job"]["status"]
        == "queued"
    )
    changed = Projection("v2")
    reloaded = _service(tmp_path, changed, backend_name=backend_name)
    assert changed.calls == []
    assert documents(reloaded) == []
    assert documents(reloaded, "bolt", "keyword") == [bolt]
    assert documents(reloaded, "citrus", "hybrid") == [orchard]
    assert not {orchard, bolt}.intersection(changed.calls)
    assert all(
        chunk.metadata["_embedding_fingerprint"] == "v1" and chunk.metadata["_embedding"]
        for chunk in reloaded._repository.datasets["catalog"].chunks
    )
    assert reloaded.ingest_document(
        dataset_id="catalog", source=fresh, text=fresh, chunk_strategy="fixed"
    )["success"]
    assert documents(reloaded) == [fresh]
    assert documents(reloaded, metadata_filter={"_embedding_fingerprint": ["v1", "v2"]}) == [fresh]
    assert documents(reloaded, metadata_filter={"_embedding_fingerprint": "v1"}) == []
    assert reloaded.drain_rebuild_queue()["drained_count"] == 1
    assert {orchard, bolt}.issubset(changed.calls)
    assert all(
        chunk.metadata["_embedding_fingerprint"] == "v2"
        for chunk in reloaded._repository.datasets["catalog"].chunks
    )
    assert set(documents(reloaded)) == {orchard, fresh}
    assert set(documents(_service(tmp_path, changed, backend_name=backend_name))) == {
        orchard,
        fresh,
    }


def test_pg_latest_is_selected_before_dense_top_k():
    """Execute the generated relational query; replace only pgvector distance syntax.

    This tests filter/LIMIT semantics with SQLite's SQL engine, not pgvector ANN
    behavior. Live PostgreSQL integration remains a separate deployment gate.
    """
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    connection.execute(
        "CREATE TABLE dataset_vector_chunks (index_id TEXT, tenant_id TEXT, source TEXT, "
        "document_version INTEGER, version_label TEXT, content TEXT, embedding REAL, "
        "metadata TEXT, source_url TEXT, chunk_index INTEGER, char_start INTEGER, "
        "char_end INTEGER, page INTEGER)"
    )
    for version, distance in [(1, 0.0), (2, 0.8)]:
        connection.execute(
            "INSERT INTO dataset_vector_chunks VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "dataset:catalog",
                "default",
                "fruit",
                version,
                f"v{version}",
                f"apple description v{version}",
                distance,
                json.dumps({"source": "fruit", "document_version": version}),
                "",
                0,
                0,
                20,
                None,
            ),
        )

    class Result:
        def __init__(self, cursor):
            self.cursor = cursor

        def mappings(self):
            return self

        def all(self):
            return [dict(row) for row in self.cursor.fetchall()]

    class Engine:
        @contextmanager
        def begin(self):
            yield self

        def execute(self, statement, params):
            sql = str(statement).replace("embedding <=> CAST(:query_vector AS vector)", "embedding")
            return Result(connection.execute(sql, params))

    fake_engine = Engine()

    class FakeBackend(DatasetVectorPgIndex):
        @property
        def _engine(self):
            return fake_engine

    backend = object.__new__(FakeBackend)
    try:
        assert backend.query("catalog", [1.0], top_k=1)[0].text.endswith("v1")
        latest = backend.query("catalog", [1.0], top_k=1, version="latest")
        assert [chunk.text for chunk in latest] == ["apple description v2"]
    finally:
        connection.close()


def test_restart_rebuilds_a_missing_vector_projection_despite_saved_source_digest(tmp_path):
    embedder = _Embedding("synthetic-model-v1", [1.0, 0.0])
    service = _service(tmp_path, embedder)
    assert service.ingest_document(
        dataset_id="catalog", source="fruit", text="apple description", chunk_strategy="fixed"
    )["success"]
    reloaded = _service(tmp_path, embedder)
    assert reloaded._vector.backend.status("catalog")["index_exists"] is True
    assert reloaded._vector.backend.delete_dataset("catalog") is True
    assert reloaded._vector.backend.status("catalog")["index_exists"] is False
    recovered = _service(tmp_path, embedder)
    status = recovered._vector.backend.status("catalog")
    assert status["index_exists"] is True
    assert status["chunk_count"] == 1
    result = recovered.query(dataset_id="catalog", query="apple", retrieval_mode="vector")
    assert any("apple description" in chunk["text"] for chunk in result["chunks"])


def test_failed_vector_sync_is_retried_with_the_original_chunk_input(tmp_path, monkeypatch):
    service = _service(tmp_path, _Embedding("synthetic-model-v1", [1.0, 0.0]))
    assert service.ingest_document(
        dataset_id="catalog", source="fruit", text="apple description", chunk_strategy="fixed"
    )["success"]
    state = service._repository.datasets["catalog"]
    assert service._vector.backend.delete_dataset("catalog")
    original_sync = service._vector.backend.replace_dataset
    calls = []

    def transient(dataset_id, chunks):
        calls.append(dataset_id)
        if len(calls) == 1:
            raise OSError("projection unavailable")
        return original_sync(dataset_id, chunks)

    monkeypatch.setattr(service._vector.backend, "replace_dataset", transient)
    service._prepare_loaded_state(state)
    assert state.index["vector_backend_sync_status"] == "failed"
    service._prepare_loaded_state(state)
    assert calls == ["catalog", "catalog"]
    assert state.index["vector_backend_sync_status"] == "synced"
    assert state.index["vector_backend_error"] == ""
    service._prepare_loaded_state(state)
    assert calls == ["catalog", "catalog"], (
        "unchanged verified projection is reused only in this process"
    )


def test_rejected_same_size_refresh_restores_original_vectors(tmp_path, monkeypatch):
    service = _service(tmp_path, _Embedding("shipment-terms-v1", [1.0, 0.0]))
    assert service.ingest_document(
        dataset_id="catalog",
        source="manual",
        document_id="manual",
        text="original shipment terms",
        chunk_strategy="fixed",
    )["success"]
    service = _service(tmp_path, _Embedding("shipment-terms-v1", [1.0, 0.0]))
    before = service.query(dataset_id="catalog", query="shipment", retrieval_mode="vector")
    assert [chunk["text"] for chunk in before["chunks"]] == ["original shipment terms"]

    replaced = False
    replace = service._vector.backend.replace_dataset

    def replace_and_mark(dataset_id, chunks):
        nonlocal replaced
        count = replace(dataset_id, chunks)
        if chunks[0].text == "rejected shipment terms":
            replaced = True
        return count

    def deadline():
        if replaced:
            raise TimeoutError("automatic source refresh deadline")

    monkeypatch.setattr(service._vector.backend, "replace_dataset", replace_and_mark)
    result = service._documents.ingest_document(
        dataset_id="catalog",
        source="manual",
        document_id="manual",
        text="rejected shipment terms",
        chunk_strategy="fixed",
        source_write_guard=deadline,
    )
    assert replaced and result["success"] is False
    after = service.query(dataset_id="catalog", query="shipment", retrieval_mode="vector")
    assert [chunk["text"] for chunk in after["chunks"]] == ["original shipment terms"]


def test_scoped_keyword_index_reuse_and_invalidation(tmp_path, monkeypatch):
    from app.infrastructure.rag.hybrid_retriever import BM25

    service = _service(tmp_path, lambda text: [1.0, 0.0], backend_name="none")
    fits = []
    original = BM25.fit

    def count_fit(index, texts):
        fits.append(tuple(texts))
        return original(index, texts)

    monkeypatch.setattr(BM25, "fit", count_fit)

    def ingest(tenant, source, text):
        result = service.ingest_document(dataset_id="kb", tenant_id=tenant, source=source,
                                         text=text, chunk_strategy="fixed")
        assert result["success"]
        return result["document"]["document_id"]

    def query(*, tenant="t1", actor="alice", mode="keyword", **kwargs):
        result = service.query(dataset_id="kb", tenant_id=tenant, query="needle",
                               access_context={"actor_id": actor, "tenant_id": tenant,
                                               "permissions": ["dataset.read"]},
                               retrieval_mode=mode, **kwargs)
        assert result["success"]
        return [row["text"] for row in result["chunks"]]

    doc = ingest("t1", "one", "tenant one needle")
    ingest("t2", "two", "tenant two needle")
    assert query() == query() == ["tenant one needle"]
    assert len(fits) == 1
    assert query(mode="hybrid") == ["tenant one needle"]
    assert len(fits) == 1
    query(mode="vector")
    assert len(fits) == 1
    assert query(actor="bob") == ["tenant one needle"]
    assert query(tenant="t2") == ["tenant two needle"]
    assert len(fits) == 3
    assert query() == ["tenant one needle"]
    assert len(fits) == 3
    ingest("t1", "extra", "additional needle")
    assert set(query()) == {"tenant one needle", "additional needle"}
    assert service.delete_document("kb", doc)["success"]
    assert query() == ["additional needle"]
    assert len(fits) == 5


def test_keyword_cache_is_bounded_and_coalesces_identical_builds(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    from app.infrastructure.rag.hybrid_retriever import BM25IndexCache

    cache = BM25IndexCache()
    with ThreadPoolExecutor(max_workers=8) as pool:
        indexes = list(pool.map(lambda _: cache.get(("scope",), ["a", "bc"]), range(24)))
    assert all(index is indexes[0] for index in indexes)
    # Framed keys distinguish document boundaries despite identical joined text.
    assert cache.get(("scope",), ["ab", "c"]) is not indexes[0]
    monkeypatch.setattr(cache, "MAX_CHARACTERS", 2)
    assert cache.get(("scope",), ["abc"]) is not cache.get(("scope",), ["abc"])

def test_keyword_cache_hot_scope_does_not_wait_for_other_build(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from app.infrastructure.rag.hybrid_retriever import BM25, BM25IndexCache

    cache = BM25IndexCache()
    original = BM25.fit
    entered, release = Event(), Event()

    def fit(index, texts):
        if texts == ["cold shipment"]:
            entered.set()
            assert release.wait(10)
        original(index, texts)

    monkeypatch.setattr(BM25, "fit", fit)
    hot = cache.get(("tenant-a",), ["hot refund"])
    with ThreadPoolExecutor(max_workers=2) as pool:
        cold = pool.submit(cache.get, ("tenant-b",), ["cold shipment"])
        try:
            assert entered.wait(5)
            assert pool.submit(cache.get, ("tenant-a",), ["hot refund"]).result(timeout=2) is hot
        finally:
            release.set()
        assert cold.result(timeout=5) is not hot
    assert cache.get(("tenant-a",), ["hot refund"]) is hot


def test_keyword_cache_uses_one_total_budget_and_lru(monkeypatch):
    from app.infrastructure.rag.hybrid_retriever import BM25IndexCache

    cache = BM25IndexCache()
    monkeypatch.setattr(cache, "MAX_DOCUMENTS", 3)
    monkeypatch.setattr(cache, "MAX_CHARACTERS", 8)
    a = cache.get(("a",), ["aa"])
    b = cache.get(("b",), ["bb"])
    assert cache.get(("a",), ["aa"]) is a
    c = cache.get(("c",), ["cc", "dd"])
    assert cache.get(("a",), ["aa"]) is a
    assert cache.get(("c",), ["cc", "dd"]) is c
    assert cache.get(("b",), ["bb"]) is not b
    assert sum(item[1] for item in cache._entries.values()) <= 3
    assert sum(item[2] for item in cache._entries.values()) <= 8


def test_keyword_cache_empty_scope_entries_are_bounded(monkeypatch):
    from app.infrastructure.rag.hybrid_retriever import BM25IndexCache

    cache = BM25IndexCache()
    monkeypatch.setattr(cache, "MAX_ENTRIES", 2)
    a = cache.get(("a",), [])
    b = cache.get(("b",), [])
    assert cache.get(("a",), []) is a
    cache.get(("c",), [])
    assert cache.get(("a",), []) is a
    assert cache.get(("b",), []) is not b
    assert len(cache._entries) == 2


def test_keyword_cache_build_failure_allows_same_scope_retry(monkeypatch):
    from app.infrastructure.rag.hybrid_retriever import BM25, BM25IndexCache

    cache = BM25IndexCache()
    original = BM25.fit

    def fail(index, texts):
        raise ValueError("index build failed")

    monkeypatch.setattr(BM25, "fit", fail)
    with pytest.raises(ValueError, match="index build failed"):
        cache.get(("a",), ["needle"])
    assert not cache._pending
    monkeypatch.setattr(BM25, "fit", original)
    assert cache.get(("a",), ["needle"]).score("needle")


@pytest.mark.parametrize("texts", [["a", "b", "c"], ["123456789"], ["a"]])
def test_keyword_cache_oversize_uses_shared_build_slots(monkeypatch, texts):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event, Lock

    from app.infrastructure.rag import hybrid_retriever as retriever

    cache = retriever.BM25IndexCache()
    monkeypatch.setattr(cache, "MAX_DOCUMENTS", 2)
    monkeypatch.setattr(cache, "MAX_CHARACTERS", 8)
    release, attempted, entered = Event(), Event(), Event()
    lock = Lock()
    slots = cache._build_slots
    attempts = active = peak = 0

    class ObservedSlots:
        def __enter__(self):
            nonlocal attempts
            with lock:
                attempts += 1
                if attempts == 4:
                    attempted.set()
            return slots.__enter__()

        def __exit__(self, *args):
            return slots.__exit__(*args)

    def fit(index, corpus):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
            if active == 2:
                entered.set()
        try:
            assert release.wait(10)
            assert corpus == texts or corpus == ["ok"]
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(cache, "_build_slots", ObservedSlots())
    monkeypatch.setattr(retriever.BM25, "fit", fit)
    with ThreadPoolExecutor(max_workers=4) as pool:
        jobs = [pool.submit(cache.get, (i,), texts if i < 3 else ["ok"]) for i in range(4)]
        try:
            assert attempted.wait(5)
            assert entered.wait(5)
        finally:
            release.set()
        for job in jobs:
            job.result(timeout=5)
    assert peak == 2
    assert not cache._pending


@pytest.mark.parametrize("texts", [["a", "b", "c"], ["123456789"]])
@pytest.mark.parametrize("fail", [False, True])
def test_keyword_cache_oversize_coalesces_without_retaining(monkeypatch, texts, fail):
    from concurrent.futures import Future, ThreadPoolExecutor
    from threading import Event, Lock

    from app.infrastructure.rag import hybrid_retriever as retriever

    cache = retriever.BM25IndexCache()
    monkeypatch.setattr(cache, "MAX_DOCUMENTS", 2)
    monkeypatch.setattr(cache, "MAX_CHARACTERS", 8)
    release, waiting = Event(), Event()
    lock = Lock()
    calls, waiters = [], 0

    class ObservedFuture(Future):
        def result(self, timeout=None):
            nonlocal waiters
            with lock:
                waiters += 1
                if waiters == 3:
                    waiting.set()
            return super().result(timeout)

    def fit(index, corpus):
        with lock:
            calls.append(list(corpus))
        assert release.wait(10)
        if fail:
            raise ValueError("synthetic failure")

    monkeypatch.setattr(retriever, "Future", ObservedFuture)
    monkeypatch.setattr(retriever.BM25, "fit", fit)
    with ThreadPoolExecutor(max_workers=4) as pool:
        jobs = [pool.submit(cache.get, ("scope",), texts) for _ in range(4)]
        try:
            assert waiting.wait(5)
        finally:
            release.set()
        if fail:
            for job in jobs:
                with pytest.raises(ValueError, match="synthetic failure"):
                    job.result(timeout=5)
        else:
            indexes = [job.result(timeout=5) for job in jobs]
            assert all(index is indexes[0] for index in indexes)
    assert calls == [texts]
    assert not cache._entries and not cache._pending
    monkeypatch.setattr(retriever.BM25, "fit", lambda index, corpus: calls.append(list(corpus)))
    first = cache.get(("scope",), texts)
    assert cache.get(("scope",), texts) is not first
    assert calls == [texts, texts, texts]
