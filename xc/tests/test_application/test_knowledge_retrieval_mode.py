"""检索模式（hybrid / vector / keyword）：仅关键词、仅向量、默认混合。"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from pydantic import ValidationError

from app.application.dataset_rag.models import DatasetAccessContext
from app.application.dataset_rag_app_service import DatasetRagApplicationService
from app.fastapi_routes.knowledge.schemas import DatasetQueryRequest
from app.infrastructure.rag import RetrievedChunk
from app.infrastructure.rag.hybrid_retriever import HybridRetriever
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor


def _ctx() -> DatasetAccessContext:
    return DatasetAccessContext(
        actor_id="alice",
        tenant_id="t1",
        permissions=frozenset({"dataset.read", "dataset.write"}),
        is_admin=False,
    )


def _service(tmp_path) -> DatasetRagApplicationService:
    return DatasetRagApplicationService(
        storage_path=tmp_path / "datasets.json",
        embedder=None,
        rebuild_workers_enabled=False,
        vector_index_backend_name="none",
    )


def _chunks() -> list[RetrievedChunk]:
    return [
        RetrievedChunk(text="退款流程需要审核退款申请。", score=0.0, chunk_index=0),
        RetrievedChunk(text="桌面安装指南与首次登录。", score=0.0, chunk_index=1),
    ]


def test_keyword_mode_returns_only_lexical_hits() -> None:
    retriever = HybridRetriever(embedder=None, top_k=2, mode="keyword")
    retriever.index(_chunks())

    hits = retriever.retrieve("退款")

    assert [hit.chunk_index for hit in hits] == [0]
    assert hits[0].source == "bm25"


def test_vector_mode_has_no_keyword_lane() -> None:
    retriever = HybridRetriever(embedder=None, top_k=2, mode="vector")
    retriever.index(_chunks())

    # embedder=None 时没有向量，只有关键词也能命中的文本不应被返回。
    assert retriever.retrieve("退款") == []


def test_invalid_mode_falls_back_to_hybrid() -> None:
    retriever = HybridRetriever(embedder=None, top_k=2, mode="unknown")
    retriever.index(_chunks())

    assert retriever.retrieve("退款")


def test_schema_accepts_modes_and_rejects_unknown() -> None:
    assert DatasetQueryRequest(query="退款", retrieval_mode="keyword").retrieval_mode == "keyword"
    with pytest.raises(ValidationError):
        DatasetQueryRequest(query="退款", retrieval_mode="semantic")


def test_query_keyword_mode_skips_unrelated_documents(tmp_path) -> None:
    service = _service(tmp_path)
    service.ingest_document(
        dataset_id="kb",
        source="退款.md",
        text="退款流程需要审核退款申请。",
        tenant_id="t1",
        access_context=_ctx(),
    )
    service.ingest_document(
        dataset_id="kb",
        source="安装.md",
        text="桌面安装指南与首次登录。",
        tenant_id="t1",
        access_context=_ctx(),
    )

    result = service.query(
        dataset_id="kb",
        query="退款",
        top_k=5,
        tenant_id="t1",
        access_context=_ctx(),
        retrieval_mode="keyword",
    )

    sources = {(row.get("metadata") or {}).get("source") for row in result["chunks"]}
    assert sources == {"退款.md"}


def test_channel_weights_rebalance_rrf() -> None:
    semantic = RetrievedChunk(text="alpha semantic passage", score=0.0, chunk_index=0)
    lexical = RetrievedChunk(text="target token passage", score=0.0, chunk_index=1)

    def embedder(text: str) -> list[float]:
        return [1.0, 0.0] if "alpha" in text or text == "target" else [0.0, 1.0]

    def ranked(**kwargs) -> list[int]:
        retriever = HybridRetriever(embedder=embedder, top_k=2, **kwargs)
        retriever.index([semantic, lexical])
        return [hit.chunk_index for hit in retriever.retrieve("target")]

    assert ranked()[0] == 0  # 默认等权：向量通道先计入，平票时靠前
    assert ranked(vector_weight=0.0)[0] == 1  # 只看关键词
    assert ranked(keyword_weight=0.0)[0] == 0  # 只看向量
    assert ranked(vector_weight=-1.0)[0] == 0  # 非法权重回落默认 1.0


@pytest.mark.parametrize("persisted", [False, True])
@pytest.mark.parametrize(
    ("vector_weight", "keyword_weight", "expected"),
    [
        (1.0, 1.0, [(0, "vector"), (1, "bm25")]),
        (0.0, 1.0, [(1, "bm25")]),
        (1.0, 0.0, [(0, "vector")]),
        (0.0, 0.0, []),
    ],
)
def test_hybrid_disabled_channels_are_not_evidence(
    persisted, vector_weight, keyword_weight, expected
) -> None:
    semantic = RetrievedChunk(text="alpha passage", score=0.9, chunk_index=0)
    lexical = RetrievedChunk(text="target token", score=0.0, chunk_index=1)
    calls: list[str] = []

    def embedder(text: str) -> list[float]:
        calls.append(text)
        return [1.0, 0.0] if "alpha" in text or text == "target" else [0.0, 1.0]

    retriever = HybridRetriever(
        embedder=embedder,
        top_k=2,
        vector_weight=vector_weight,
        keyword_weight=keyword_weight,
        vector_candidates=[semantic] if persisted else None,
    )
    retriever.index([semantic, lexical])
    hits = retriever.retrieve("target")
    assert [(hit.chunk_index, hit.source) for hit in hits] == expected
    assert all(hit.score > 0 for hit in hits)
    assert bool(calls) == (not persisted and vector_weight > 0)


@pytest.mark.parametrize(
    ("vector_weight", "keyword_weight", "source"),
    [(1.0, 1.0, "hybrid"), (0.0, 1.0, "bm25"), (1.0, 0.0, "vector")],
)
def test_hybrid_source_reports_only_enabled_channels(vector_weight, keyword_weight, source) -> None:
    chunk = RetrievedChunk(text="target token", score=0.9)
    retriever = HybridRetriever(
        vector_weight=vector_weight, keyword_weight=keyword_weight, vector_candidates=[chunk]
    )
    retriever.index([chunk])
    hits = retriever.retrieve("target")
    assert len(hits) == 1
    assert hits[0].source == source
    assert hits[0].score == pytest.approx((vector_weight + keyword_weight) / 61)


def test_schema_bounds_channel_weights() -> None:
    assert DatasetQueryRequest(query="退款", keyword_weight=2.5).keyword_weight == 2.5
    with pytest.raises(ValidationError):
        DatasetQueryRequest(query="退款", vector_weight=11.0)
    with pytest.raises(ValidationError):
        DatasetQueryRequest(query="退款", keyword_weight=-0.5)


def test_dispatcher_passes_retrieval_mode(trusted_actor) -> None:
    from app.domain.shared_services.tools_workflow_memory_rag import (
        _registered_router_dataset_rag,
    )

    actor = trusted_actor(permissions=["dataset.read"])
    with patch("app.application.dataset_rag_app_service.get_dataset_rag_app_service") as mock_get:
        mock_get.return_value.query.return_value = {"success": True, "chunks": []}
        _registered_router_dataset_rag(
            "query",
            {
                "dataset_id": "ds1",
                "query": "退款",
                "include_answer": "false",
                "retrieval_mode": "keyword",
                "vector_weight": 2.5,
                "keyword_weight": 0.5,
            },
            actor.context,
            "admin",
            "",
        )

    assert mock_get.return_value.query.call_args.kwargs["retrieval_mode"] == "keyword"
    assert mock_get.return_value.query.call_args.kwargs["vector_weight"] == 2.5
    assert mock_get.return_value.query.call_args.kwargs["keyword_weight"] == 0.5


@pytest.mark.parametrize(
    ("mode", "vector_weight", "vector_enabled"),
    [("hybrid", 0.0, False), ("vector", 0.0, True), ("hybrid", -1.0, True)],
)
def test_disabled_dense_lane_preserves_authorized_keyword_budget(
    tmp_path, monkeypatch, mode, vector_weight, vector_enabled
):
    from dataclasses import replace

    service = DatasetRagApplicationService(
        storage_path=tmp_path / "datasets.json",
        vector_index_path=tmp_path / "vectors.sqlite",
        vector_index_backend_name="sqlite",
        embedder=lambda text: [0.8, 0.6] if text == "visible passage" else [1.0, 0.0],
        rebuild_workers_enabled=False,
    )
    for source, text, metadata in (
        ("visible", "visible passage", {}),
        ("hidden", "restricted passage", {"acl": {"allow_actors": ["alice"]}}),
    ):
        assert service.ingest_document(
            dataset_id="kb",
            source=source,
            text=text,
            tenant_id="t1",
            chunk_strategy="fixed",
            metadata=metadata,
            access_context=_ctx(),
        )["success"]
    reader = DatasetAccessContext(
        actor_id="bob",
        tenant_id="t1",
        permissions=frozenset({"dataset.read"}),
        is_admin=False,
    )
    gap_options = {"dataset_id": "kb", "tenant_id": "t1", "access_context": reader}
    before_gaps = service.query_gaps(**gap_options)
    assert before_gaps == {"success": True, "dataset_id": "kb", "gaps": [], "total": 0}
    gap_path = tmp_path / "dataset_query_gaps.json"
    before_gap_bytes = gap_path.read_bytes() if gap_path.exists() else None
    with service._repository.lock:
        state = service._repository.datasets["kb"]
        visible = next(chunk for chunk in state.chunks if chunk.text == "visible passage")
        hidden = next(chunk for chunk in state.chunks if chunk.text == "restricted passage")
        state.chunks = [
            replace(
                chunk,
                char_start=number * 100,
                char_end=number * 100 + len(chunk.text),
                metadata=dict(chunk.metadata or {}),
            )
            for chunk, count in ((visible, 10001), (hidden, 400))
            for number in range(count)
        ]
        state.group_chunks(renumber=True)
        service._vector._sync_vector_index_locked(state)
        assert state.index["vector_backend_sync_status"] == "synced"

    candidate_calls = []
    original_query = service._vector._query_vector_index_candidates

    def observed_candidates(**kwargs):
        candidate_calls.append(kwargs["top_k"])
        return original_query(**kwargs)

    monkeypatch.setattr(service._vector, "_query_vector_index_candidates", observed_candidates)
    monkeypatch.setattr(
        "app.application.dataset_rag.retrieval._auto_rerank_available", lambda: False
    )
    result = service.query(
        dataset_id="kb",
        query="visible",
        tenant_id="t1",
        access_context=reader,
        retrieval_mode=mode,
        vector_weight=vector_weight,
        keyword_weight=1.0,
        top_k=5,
        rerank=False,
        mmr_lambda=0.0,
    )
    if vector_enabled:
        assert candidate_calls == [400]
        assert result == {
            "success": False,
            "dataset_id": "kb",
            "chunks": [],
            "message": "authorized vector fallback exceeds 10000 chunks",
        }
    else:
        assert candidate_calls == []
        assert result["success"] is True
        assert result["vector_backend_used"] is False
        assert [chunk["text"] for chunk in result["chunks"]] == ["visible passage"] * 5
    assert service.query_gaps(**gap_options) == before_gaps
    assert (gap_path.read_bytes() if gap_path.exists() else None) == before_gap_bytes


@pytest.mark.parametrize("backend", ["none", "sqlite"])
@pytest.mark.parametrize("failure", ["empty", "exception"])
def test_embedding_outage_is_not_a_knowledge_gap(tmp_path, monkeypatch, backend, failure):
    available = True

    def embedder(text: str) -> list[float]:
        if text == "refund":
            if not available:
                if failure == "exception":
                    raise OSError("synthetic embedding unavailable")
                return []
            return [1.0, 0.0]
        if text == "unrelated":
            return [0.0, 1.0]
        return [1.0, 0.0]

    service = DatasetRagApplicationService(
        storage_path=tmp_path / "datasets.json",
        vector_index_path=tmp_path / "vectors.sqlite",
        vector_index_backend_name=backend,
        embedder=embedder,
        rebuild_workers_enabled=False,
    )
    monkeypatch.setattr(
        "app.application.dataset_rag.retrieval._auto_rerank_available", lambda: False
    )
    assert service.ingest_document(
        dataset_id="kb",
        source="policy.md",
        text="refund policy",
        tenant_id="t1",
        access_context=_ctx(),
        chunk_strategy="fixed",
    )["success"]
    options = {"dataset_id": "kb", "tenant_id": "t1", "access_context": _ctx()}
    gap_path = tmp_path / "dataset_query_gaps.json"
    before = gap_path.read_bytes() if gap_path.exists() else None

    def query(text: str, mode: str = "vector") -> dict:
        return service.query(**options, query=text, retrieval_mode=mode, mmr_lambda=0.0)

    assert query("refund")["chunks"]
    available = False
    for _ in range(2):
        result = query("refund")
        assert not result["success"] and not result["chunks"]
        assert result["error_code"] == "vector_retrieval_unavailable"
        assert result["index"]["vector_retrieval_incomplete"] is True
    hybrid = query("refund", "hybrid")
    assert hybrid["success"] and hybrid["chunks"]
    assert hybrid["index"]["vector_retrieval_incomplete"] is True
    keyword = query("refund", "keyword")
    assert keyword["success"] and keyword["chunks"]
    assert not keyword["index"].get("vector_retrieval_incomplete")
    assert service.query_gaps(**options)["gaps"] == []
    assert (gap_path.read_bytes() if gap_path.exists() else None) == before

    available = True
    assert query("refund")["chunks"]
    miss = query("unrelated")
    assert miss["success"] and not miss["chunks"]
    gaps = service.query_gaps(**options)["gaps"]
    assert [(gap["query"], gap["count"]) for gap in gaps] == [("unrelated", 1)]


@pytest.mark.parametrize("failure", ["empty", "exception"])
@pytest.mark.parametrize("mode", ["vector", "hybrid"])
def test_multi_pool_embedding_outage_is_not_a_knowledge_gap(tmp_path, monkeypatch, failure, mode):
    pooling = False
    unavailable = False

    def embedder(text):
        if pooling and unavailable and text == "refund":
            if failure == "exception":
                raise OSError("synthetic fusion embedding unavailable")
            return []
        return [1.0, 0.0]

    service = DatasetRagApplicationService(
        storage_path=tmp_path / "datasets.json",
        embedder=embedder,
        rebuild_workers_enabled=False,
        vector_index_backend_name="none",
    )
    monkeypatch.setattr(
        "app.application.dataset_rag.retrieval._auto_rerank_available", lambda: False
    )
    for key in ("a", "b"):
        assert service.ingest_document(
            dataset_id=key,
            source="policy.md",
            text="refund policy",
            tenant_id="t1",
            access_context=_ctx(),
            chunk_strategy="fixed",
        )["success"]

    rank = service._answers._pool_retrieve

    def rank_in_pool(*args, **kwargs):
        nonlocal pooling
        assert args[0]
        pooling = True
        try:
            return rank(*args, **kwargs)
        finally:
            pooling = False

    monkeypatch.setattr(service._answers, "_pool_retrieve", rank_in_pool)
    options = dict(
        dataset_ids=["a", "b"],
        query="refund",
        tenant_id="t1",
        access_context=_ctx(),
        retrieval_mode=mode,
        mmr_lambda=0.0,
    )
    assert service.multi_query(**options)["chunks"]
    gap_path = tmp_path / "dataset_query_gaps.json"
    before = gap_path.read_bytes() if gap_path.exists() else None
    unavailable = True
    result = service.multi_query(**options)
    assert len(result["datasets"]) == 2
    assert result["index"]["vector_retrieval_incomplete"] is True
    if mode == "vector":
        assert not result["success"] and not result["chunks"]
        assert result["error_code"] == "vector_retrieval_unavailable"
    else:
        assert result["success"] and result["chunks"]
        assert {row["dataset_id"] for row in result["chunks"]} <= {"a", "b"}
    assert (gap_path.read_bytes() if gap_path.exists() else None) == before
    unavailable = False
    recovered = service.multi_query(**options)
    assert recovered["success"] and recovered["chunks"]
    assert not (recovered.get("index") or {}).get("vector_retrieval_incomplete")


@pytest.mark.parametrize("incomplete", [False, True])
def test_low_relevance_refusal_distinguishes_vector_outage(tmp_path, monkeypatch, incomplete):
    import asyncio

    service = _service(tmp_path)
    answers = service._answers
    payload = {
        "success": True,
        "chunks": [{"source": "policy.md", "text": "partial evidence"}],
        "answer_grounded": False,
        "index": {"vector_retrieval_incomplete": incomplete},
    }
    monkeypatch.setattr(answers, "_query", lambda **kwargs: dict(payload))
    gaps = []
    monkeypatch.setattr(answers, "_record_query_gap", lambda *args: gaps.append(args))
    result = answers.answer(dataset_id="kb", query="refund", tenant_id="t1")
    assert result["no_answer"] is True

    async def collect():
        return [
            event
            async for event in answers.stream_answer(dataset_id="kb", query="refund", tenant_id="t1")
        ]

    meta, delta, done = asyncio.run(collect())
    assert meta["event"] == "meta"
    assert meta["data"].get("vector_retrieval_incomplete", False) is incomplete
    assert done["event"] == "done" and done["data"]["no_answer"] is True
    assert delta["data"]["text"] == done["data"]["answer"] == result["answer"]
    assert ("暂无法确认" in result["answer"]) is incomplete
    assert ("请补充资料" in result["answer"]) is not incomplete
    assert len(gaps) == (0 if incomplete else 2)
