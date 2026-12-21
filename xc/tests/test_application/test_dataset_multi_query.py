"""跨知识库联合检索（multi-dataset query）测试。

覆盖：
- 多数据集结果按 RRF 融合并标注来源 dataset_id
- 空 dataset_ids 明确失败
- ACL / 权限收窄在跨库时仍然生效（融合不会放大可见范围）
- 联合问答复用引用合成
- HTTP 路由参数校验与动作分发
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.application.dataset_rag.models import DatasetAccessContext
from app.application.dataset_rag_app_service import DatasetRagApplicationService

_REFUND = "退款政策：签收后七天内可以申请退款，审核通过后原路退回。" * 12
_INVOICE = "发票规则：支持开具电子发票，红冲需要提供原发票号码。" * 12


def _service(tmp_path) -> DatasetRagApplicationService:
    return DatasetRagApplicationService(
        storage_path=tmp_path / "datasets.json",
        embedder=None,
        rebuild_workers_enabled=False,
        vector_index_backend_name="none",
    )


def _ctx(
    actor: str = "alice", *, permissions: frozenset[str] | None = None
) -> DatasetAccessContext:
    return DatasetAccessContext(
        actor_id=actor,
        tenant_id="t1",
        permissions=(
            frozenset({"dataset.read", "dataset.write"}) if permissions is None else permissions
        ),
        is_admin=False,
    )


def _seed(service: DatasetRagApplicationService, *, acl: dict | None = None) -> None:
    metadata = {"acl": acl} if acl else {}
    service.ingest_document(
        dataset_id="kb-refund",
        source="退款.md",
        text=_REFUND,
        tenant_id="t1",
        chunk_strategy="fixed",
        metadata=metadata,
        access_context=_ctx(),
    )
    service.ingest_document(
        dataset_id="kb-invoice",
        source="发票.md",
        text=_INVOICE,
        tenant_id="t1",
        chunk_strategy="fixed",
        metadata=metadata,
        access_context=_ctx(),
    )


def test_multi_query_fuses_results_from_each_dataset(tmp_path) -> None:
    service = _service(tmp_path)
    _seed(service)

    result = service.multi_query(
        dataset_ids=["kb-refund", "kb-invoice"],
        query="退款和发票怎么处理",
        top_k=4,
        tenant_id="t1",
        access_context=_ctx(),
    )

    assert result["success"] is True
    assert {row["dataset_id"] for row in result["chunks"]} == {"kb-refund", "kb-invoice"}
    assert [row["score"] for row in result["chunks"]] == sorted(
        (row["score"] for row in result["chunks"]), reverse=True
    )
    assert [item["dataset_id"] for item in result["datasets"]] == ["kb-refund", "kb-invoice"]
    for key in ("kb-refund", "kb-invoice"):
        assert service.query_gaps(key, access_context=_ctx())["total"] == 0


def test_multi_query_deduplicates_dataset_ids(tmp_path) -> None:
    service = _service(tmp_path)
    _seed(service)

    result = service.multi_query(
        dataset_ids=["kb-refund", "kb-refund"],
        query="退款",
        tenant_id="t1",
        access_context=_ctx(),
    )

    assert result["dataset_ids"] == ["kb-refund"]
    assert [item["dataset_id"] for item in result["datasets"]] == ["kb-refund"]


def test_multi_query_requires_dataset_ids(tmp_path) -> None:
    result = _service(tmp_path).multi_query(dataset_ids=[], query="退款", access_context=_ctx())

    assert result["success"] is False
    assert result["message"] == "dataset_ids is required"


def test_multi_query_keeps_acl_scope_per_dataset(tmp_path) -> None:
    service = _service(tmp_path)
    _seed(service, acl={"allow_actors": ["alice"]})

    result = service.multi_query(
        dataset_ids=["kb-refund", "kb-invoice"],
        query="退款和发票怎么处理",
        top_k=4,
        tenant_id="t1",
        access_context=_ctx("bob"),
    )

    assert result["success"] is True
    assert result["chunks"] == []


def test_multi_query_denied_context_fails_without_leaking(tmp_path) -> None:
    service = _service(tmp_path)
    _seed(service)

    result = service.multi_query(
        dataset_ids=["kb-refund", "kb-invoice"],
        query="退款",
        tenant_id="t1",
        access_context=_ctx(permissions=frozenset()),
    )

    assert result["success"] is False
    assert result["chunks"] == []
    assert {item["dataset_id"] for item in result["failed_datasets"]} == {
        "kb-refund",
        "kb-invoice",
    }
    for key in ("kb-refund", "kb-invoice"):
        assert service.query_gaps(key, access_context=_ctx())["total"] == 0


def test_multi_answer_synthesizes_citations_across_datasets(tmp_path) -> None:
    service = _service(tmp_path)
    _seed(service)

    result = service.multi_answer(
        dataset_ids=["kb-refund", "kb-invoice"],
        query="退款和发票怎么处理",
        top_k=4,
        tenant_id="t1",
        access_context=_ctx(),
        llm_call=lambda _question, _prompt: "退款七天内可申请，发票可开电子票 [1]。",
    )

    assert result["success"] is True
    assert "退款" in result["answer"]
    assert result["citations"] and result["citations"][0]["index"] == 1
    assert result["citations"][0]["dataset_id"] == result["chunks"][0]["dataset_id"]
    assert result["answer_citation_occurrences"] == [{"index": 1, "offset": result["answer"].index("。")}]


def test_multi_query_route_validates_and_dispatches() -> None:
    from fastapi.responses import JSONResponse

    from app.fastapi_routes.knowledge.document_routes import DocumentRoutes

    calls: list[dict] = []

    def _dispatch(**kwargs):
        calls.append(kwargs)
        return JSONResponse({"success": True})

    routes = DocumentRoutes(dispatch=lambda: _dispatch, uploads=lambda: None)
    app = FastAPI()
    app.include_router(routes.ingestion)
    client = TestClient(app, raise_server_exceptions=False)

    response = client.post(
        "/datasets/multi-query",
        json={"dataset_ids": ["kb-a", "kb-b", "kb-a"], "query": "退款", "top_k": 3},
    )
    empty = client.post("/datasets/multi-query", json={"dataset_ids": [], "query": "退款"})
    too_many = client.post(
        "/datasets/multi-query",
        json={"dataset_ids": [f"kb-{index}" for index in range(11)], "query": "退款"},
    )

    assert response.status_code == 200
    assert calls[0]["action"] == "multi_query"
    assert calls[0]["params"]["dataset_ids"] == ["kb-a", "kb-b"]
    assert calls[0]["params"]["query"] == "退款"
    assert empty.status_code == 422
    assert too_many.status_code == 422

@pytest.mark.parametrize("method", ["multi_query", "multi_answer"])
def test_multi_gap_preserves_original_across_rewrites_and_reopen(tmp_path, monkeypatch, method):
    from app.infrastructure.llm import query_rewrite

    service = _service(tmp_path)
    _seed(service)
    rewrite_calls = []
    retrieval_calls = []

    def rewrite(question, history):
        rewrite_calls.append(question)
        return f"改写问题{len(rewrite_calls)}"

    def retrieve(**kwargs):
        retrieval_calls.append(kwargs)
        return {
            "success": kwargs["dataset_id"] != "denied",
            "chunks": [],
            "tenant_id": "t1",
            "query": kwargs["query"],
        }

    monkeypatch.setattr(query_rewrite, "rewrite_query", rewrite)
    monkeypatch.setattr(service._retrieval, "query", retrieve)
    ctx = _ctx()
    history = [{"role": "user", "content": "上一条"}]
    for _ in range(2):
        result = getattr(service, method)(
            dataset_ids=["kb-refund", "kb-invoice", "kb-refund", "denied"],
            query="原始问题",
            history=history,
            tenant_id="t1",
            access_context=ctx,
        )
        assert result["success"] is True
        assert result["original_query"] == "原始问题"
    assert rewrite_calls == ["原始问题", "原始问题"]
    assert [call["query"] for call in retrieval_calls] == ["改写问题1"] * 3 + ["改写问题2"] * 3
    assert all(call["access_context"] == ctx for call in retrieval_calls)

    # No-history requests still record the submitted question, not a prior rewrite.
    service.multi_query(
        dataset_ids=["kb-refund", "kb-invoice"],
        query="另一个原始问题",
        tenant_id="t1",
        access_context=ctx,
    )
    assert len(rewrite_calls) == 2
    reopened = _service(tmp_path)
    other = DatasetAccessContext(
        actor_id="bob", tenant_id="t2", permissions=frozenset({"dataset.read"}), is_admin=False
    )
    for key in ("kb-refund", "kb-invoice"):
        gaps = reopened.query_gaps(key, access_context=ctx)
        assert {(row["query"], row["count"]) for row in gaps["gaps"]} == {
            ("原始问题", 2),
            ("另一个原始问题", 1),
        }
        assert reopened.query_gaps(key, access_context=other)["total"] == 0
    assert reopened.query_gaps("denied", access_context=ctx)["total"] == 0

@pytest.mark.parametrize("with_empty", [False, True])
def test_multi_answer_records_only_authorized_gaps_before_fusion(tmp_path, monkeypatch, with_empty):
    from app.infrastructure.llm import query_rewrite

    service = _service(tmp_path)
    _seed(service)
    ctx = _ctx()
    original = "这些条款怎么处理"
    # Both real datasets match one term, but neither can answer the entire question.
    rewritten = "退款 发票 alpha bravo charlie delta echo foxtrot golf hotel"
    monkeypatch.setattr(query_rewrite, "rewrite_query", lambda *_: rewritten)
    query = service._retrieval.query

    def retrieve(**kwargs):
        if kwargs["dataset_id"] == "denied":
            return {"success": False, "chunks": [], "tenant_id": "t1"}
        result = query(**kwargs)
        assert result["success"] and result["chunks"] and result["answer_grounded"] is False
        if with_empty and kwargs["dataset_id"] == "kb-invoice":
            result["chunks"] = []
        return result

    monkeypatch.setattr(service._retrieval, "query", retrieve)
    for _ in range(2):
        result = service.multi_answer(
            dataset_ids=["kb-refund", "kb-invoice", "kb-refund", "denied"],
            query=original, history=[{"role": "user", "content": "上一条"}], top_k=1,
            tenant_id="t1", access_context=ctx, min_relevance=1.0,
        )
        assert result["no_answer"] and len(result["chunks"]) == 1
    reopened = _service(tmp_path)
    other = DatasetAccessContext(actor_id="bob", tenant_id="t2",
                                 permissions=frozenset({"dataset.read"}), is_admin=False)
    for dataset in ("kb-refund", "kb-invoice"):
        rows = reopened.query_gaps(dataset, access_context=ctx)["gaps"]
        assert [(row["query"], row["count"]) for row in rows] == [(original, 2)]
        assert reopened.query_gaps(dataset, access_context=other)["total"] == 0
    assert reopened.query_gaps("denied", access_context=ctx)["total"] == 0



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
            dataset_id=key, source="policy.md", text="refund policy",
            tenant_id="t1", access_context=_ctx(), chunk_strategy="fixed",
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
    options = dict(dataset_ids=["a", "b"], query="refund", tenant_id="t1",
                   access_context=_ctx(), retrieval_mode=mode, mmr_lambda=0.0)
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
