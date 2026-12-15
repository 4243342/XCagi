"""Exercise per-anchor scores through the existing retrieval and HTTP paths."""

from __future__ import annotations

import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.application.dataset_rag.models import DatasetAccessContext
from app.application.dataset_rag_app_service import DatasetRagApplicationService
from app.infrastructure.rag import reranker
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor

READER = DatasetAccessContext(
    actor_id="7", tenant_id="7", permissions=frozenset({"dataset.read", "dataset.write"})
)
KB = "persy-knowledge"
SCORES = {"STRONG": 0.95, "EQUAL": 0.70, "NOISE": 0.10}


class FixedScores:
    def __init__(self):
        self.batches = []

    def rerank(self, query, passages):
        self.batches.append(passages)
        return [next(score for word, score in SCORES.items() if word in text) for text in passages]


@pytest.fixture
def model(monkeypatch):
    monkeypatch.setenv("FHD_RERANK_UNIT_MODEL", "fastembed:scoped-model")
    engine = reranker.CrossEncoderReranker("scoped-model")
    engine._backend = "fastembed"
    engine._model = FixedScores()
    monkeypatch.setattr(reranker, "get_default_reranker", lambda **_: engine)
    return engine


@pytest.fixture
def service(tmp_path, monkeypatch, model):
    path = tmp_path / "datasets.json"
    monkeypatch.setenv("DATASET_RAG_STORE_PATH", str(path))
    instance = DatasetRagApplicationService(
        storage_path=path,
        embedder=None,
        rebuild_workers_enabled=False,
        vector_index_backend_name="none",
    )
    for key, words in ((KB, SCORES), ("a", ["STRONG", "NOISE"]), ("b", ["EQUAL"])):
        for word in words:
            saved = instance.ingest_document(
                dataset_id=key,
                source=f"{word}.md",
                text=f"退款政策 {word} 签收后申请退款。",
                document_id=word,
                tenant_id="7",
                access_context=READER,
                metadata={"context": "EXTRA", "table_context": "EXTRA"},
            )
            assert saved["success"], saved
    return instance


def options(multi, threshold=0.70):
    return {
        **({"dataset_ids": ["a", "b"]} if multi else {"dataset_id": KB}),
        "access_context": READER,
        "query": "退款政策",
        "top_k": 5,
        "rerank_score_threshold": threshold,
    }


def assert_filtered(result):
    assert result["success"], result
    assert [row["score"] for row in result["chunks"]] == [0.95, 0.70]
    assert result["rerank_filter"]["threshold"] == 0.70
    assert result["rerank_filter"]["evidence_scope"] == "anchors_only"
    assert result["rerank_filter"]["scale"] == "unit_interval"
    assert "NOISE" not in str(result["chunks"])
    assert "EXTRA" not in str(result["chunks"])


@pytest.mark.parametrize("multi", [False, True])
def test_final_batch_is_inclusive_and_precedes_mmr(service, model, multi, monkeypatch):
    monkeypatch.setattr(
        "app.application.dataset_rag.retrieval._auto_rerank_available", lambda: True
    )
    run = service.multi_query if multi else service.query
    result = run(**options(multi), mmr_lambda=0.9, expand_section=True, context_window=2)
    assert_filtered(result)
    assert [len(batch) for batch in model._model.batches] == [3]
    if multi:
        assert [row["dataset_id"] for row in result["chunks"]] == ["a", "b"]
    assert len(run(**options(multi, 0.0))["chunks"]) == 3
    assert len(run(**{**options(multi), "top_k": 1})["chunks"]) == 1


@pytest.mark.parametrize("multi", [False, True])
def test_answers_cite_only_admitted_anchors_and_keep_grounding(service, multi):
    prompts = []

    def answer(query, prompt):
        prompts.append(prompt)
        return "退款 [1]，期限 [2]"

    run = service.multi_answer if multi else service.answer
    result = run(**options(multi), llm_call=answer)
    assert_filtered(result)
    assert len(result["citations"]) == 2
    assert [source["dataset_id"] for source in result["citations"]] == (
        ["a", "b"] if multi else [KB, KB]
    )
    assert "NOISE" not in prompts[0] and "EXTRA" not in prompts[0]
    empty = run(**options(multi, 0.96), llm_call=answer)
    assert empty["success"] and empty["no_answer"] and not empty["answer_grounded"]
    assert empty["chunks"] == empty["citations"] == []
    low = run(
        **{**options(multi), "query": "退款政策 是否支持跨省换货"}, min_relevance=1, llm_call=answer
    )
    assert low["chunks"] and low["no_answer"] and not low["citations"]
    assert len(prompts) == 1


@pytest.mark.parametrize("multi", [False, True])
@pytest.mark.parametrize(
    "failure",
    [
        "missing",
        "unknown",
        "fallback",
        "length",
        "nan",
        "infinite",
        "negative",
        "raw",
        "bool",
        "text",
        "error",
    ],
)
def test_strict_failure_never_falls_back(service, model, multi, failure, monkeypatch):
    if failure == "missing":
        monkeypatch.setattr(reranker, "get_default_reranker", lambda **_: None)
    elif failure == "unknown":
        monkeypatch.delenv("FHD_RERANK_UNIT_MODEL")
    elif failure == "fallback":
        monkeypatch.setenv("FHD_RERANK_UNIT_MODEL", "sentence-transformers:scoped-model")
    elif failure == "error":

        def down(*args):
            raise RuntimeError("private diagnostics")

        monkeypatch.setattr(model, "score", down)
    else:
        values = {
            "nan": float("nan"),
            "infinite": float("inf"),
            "negative": -0.1,
            "raw": 2.5,
            "bool": True,
            "text": "0.95",
        }
        monkeypatch.setattr(
            model._model,
            "rerank",
            lambda *_: [0.9] if failure == "length" else [0.95, 0.7, values[failure]],
        )
    run = service.multi_answer if multi else service.answer
    result = run(**options(multi, 0), llm_call=lambda *_: pytest.fail("model should not run"))
    assert not result["success"] and result["error_code"] == "rerank_unavailable"
    assert result["chunks"] == result["citations"] == []
    assert "rerank_filter" not in result and "private diagnostics" not in str(result)
    if failure == "missing":
        assert run(**options(multi, None), rerank=True, llm_call=lambda *_: "ok")["chunks"]


@pytest.mark.parametrize("multi", [False, True])
def test_revocation_while_scoring_drops_anchor(service, model, multi, monkeypatch):
    score = model.score

    def revoke(query, passages):
        result = service.update_document_acl(
            "a" if multi else KB, "STRONG", acl={"deny_actors": ["7"]}, access_context=READER
        )
        assert result["success"], result
        return score(query, passages)

    monkeypatch.setattr(model, "score", revoke)
    run = service.multi_query if multi else service.query
    result = run(**options(multi))
    assert [row["score"] for row in result["chunks"]] == [0.70]


@pytest.mark.parametrize("method", ["multi_query", "multi_answer"])
@pytest.mark.parametrize("stage", ["second_query", "global_ranking"])
def test_multi_revocation_without_floor(service, method, stage, monkeypatch):
    def revoke():
        result = service.update_document_acl(
            "a", "STRONG", acl={"deny_actors": ["7"]}, access_context=READER
        )
        assert result["success"], result

    if stage == "second_query":
        query = service._retrieval.query

        def retrieve(**kwargs):
            if kwargs["dataset_id"] == "b":
                revoke()
            return query(**kwargs)

        monkeypatch.setattr(service._retrieval, "query", retrieve)
    else:
        rank = service._answers._pool_retrieve

        def rank_then_revoke(*args, **kwargs):
            rows = rank(*args, **kwargs)
            assert any("STRONG" in row["text"] for row in rows)
            revoke()
            return rows

        monkeypatch.setattr(service._answers, "_pool_retrieve", rank_then_revoke)

    prompts = []

    def answer(_question, prompt):
        prompts.append(prompt)
        return "退款 [1]"

    kwargs = {"llm_call": answer} if method == "multi_answer" else {}
    result = getattr(service, method)(**options(True, None), rerank=True, **kwargs)
    assert result["success"], result
    assert any("EQUAL" in row["text"] for row in result["chunks"])
    assert "STRONG" not in str(result["chunks"])
    assert "STRONG" not in str(result["citations"])
    if method == "multi_answer":
        assert prompts and "STRONG" not in prompts[0]


def test_multi_ordinary_rebuilds_context_from_current_rows(service, monkeypatch):
    rank = service._answers._pool_retrieve

    def stale_projection(*args, **kwargs):
        rows = rank(*args, **kwargs)
        for row in rows:
            row["metadata"]["context"] = "STALE_PROJECTION"
        return rows

    monkeypatch.setattr(service._answers, "_pool_retrieve", stale_projection)
    result = service.multi_query(**options(True, None), rerank=True, context_window=1)
    assert result["success"] and result["chunks"]
    assert all(row["metadata"]["context"] == "EXTRA" for row in result["chunks"])
    assert "STALE_PROJECTION" not in str(result)


def test_mounted_routes_and_stream(
    service, model, trusted_actor, local_tools, monkeypatch, tmp_path
):
    from app.application.agent_orchestrator import InMemoryAgentRunRepository
    from app.fastapi_routes import knowledge_v1

    actor = trusted_actor(user_id=7, tenant_id=7, permissions=["dataset.read"])
    repo = InMemoryAgentRunRepository()
    monkeypatch.setenv("XCAGI_TOOL_IDEMPOTENCY_PATH", str(tmp_path / "claims.sqlite"))
    monkeypatch.setattr(
        "app.application.agent_orchestrator.orchestrator.get_agent_run_repository", lambda: repo
    )
    monkeypatch.setattr("app.application.dataset_rag_app_service._dataset_rag_app_service", service)
    monkeypatch.setattr(
        knowledge_v1, "_merge_persy_recall", lambda *_args, **_kw: pytest.fail("unscored memory")
    )
    monkeypatch.setattr(
        "app.infrastructure.llm.knowledge_answer.get_kb_answer_llm_call",
        lambda: lambda *_: "退款 [1] [2]",
    )

    async def stream(query, prompt):
        assert "NOISE" not in prompt and "EXTRA" not in prompt
        yield "退款 [1] [2]"

    monkeypatch.setattr(
        "app.infrastructure.llm.knowledge_answer.get_kb_answer_stream", lambda: stream
    )
    app = FastAPI()
    app.include_router(knowledge_v1.router)
    base = "/api/knowledge/v1/datasets/"
    path = base + KB + "/query"
    payload = {"query": "退款政策", "rerank_score_threshold": 0.7}
    with TestClient(app, headers=actor.headers) as client:
        for bad in (True, "0.7", -0.01, 1.01):
            assert (
                client.post(path, json={**payload, "rerank_score_threshold": bad}).status_code
                == 422
            )
        for include in (True, False):
            for url, extra in [(path, {}), (base + "multi-query", {"dataset_ids": ["a", "b"]})]:
                reply = client.post(url, json={**payload, **extra, "include_answer": include})
                assert reply.status_code == 200, reply.text
                assert_filtered(reply.json())
                assert len(reply.json()["citations"]) == (2 if include else 0)

        def events(threshold):
            response = client.post(
                path + "/stream", json={**payload, "rerank_score_threshold": threshold}
            )
            assert response.status_code == 200, response.text
            return [
                json.loads(line[6:])
                for line in response.text.splitlines()
                if line.startswith("data: ")
            ]

        result = events(0.70)
        assert_filtered(result[0])
        assert len(result[-1]["citations"]) == 2
        empty = events(1)
        assert empty[0]["success"] and empty[-1]["no_answer"] and not empty[-1]["citations"]
        refused = client.post(path, json={**payload, "rerank_score_threshold": 1}).json()
        assert refused["success"] and refused["no_answer"] and not refused["citations"]
        monkeypatch.delenv("FHD_RERANK_UNIT_MODEL")
        for url, extra in [(path, {}), (base + "multi-query", {"dataset_ids": ["a", "b"]})]:
            failure = client.post(url, json={**payload, **extra}).json()
            assert not failure["success"] and "逐片精排" in failure["message"]
            assert failure["error_code"] == "rerank_unavailable" and not failure["chunks"]
        failed = events(0.70)
        assert not failed[0]["success"] and failed[-1]["error_code"] == "rerank_unavailable"


@pytest.mark.parametrize("multi", [False, True])
def test_latest_version_and_tenant_are_checked_before_and_after_ranking(
    service, model, multi, monkeypatch
):
    key = "a" if multi else KB
    other = service.ingest_document(
        dataset_id=key, source="outside.md", text="退款政策 OTHER", tenant_id="other"
    )
    assert other["success"], other
    score = model.score

    def update(query, passages):
        assert "OTHER" not in str(passages)
        saved = service.ingest_document(
            dataset_id=key,
            source="STRONG.md",
            text="退款政策 UPDATED",
            tenant_id="7",
            access_context=READER,
        )
        assert saved["success"], saved
        return score(query, passages)

    monkeypatch.setattr(model, "score", update)
    run = service.multi_query if multi else service.query
    result = run(**options(multi), version="latest")
    assert [row["score"] for row in result["chunks"]] == [0.70]


def test_adjacent_rejected_anchor_and_budget_do_not_reenter_prompt(service, model, monkeypatch):
    block = "退款政策 STRONG " + "甲" * 588
    assert len(block) == 600
    saved = service.ingest_document(
        dataset_id="window",
        source="policy.md",
        text=block + "退款政策 NOISE 错误证据",
        chunk_strategy="fixed",
        chunk_size=600,
        chunk_overlap=0,
        tenant_id="7",
        access_context=READER,
    )
    assert saved["success"], saved
    prompts = []
    result = service.answer(
        **{**options(False), "dataset_id": "window"},
        llm_call=lambda _, prompt: prompts.append(prompt) or "[1]",
        max_context_chars=500,
        expand_section=True,
    )
    assert len(model._model.batches[0]) == 2
    assert len(result["chunks"]) == 1 and "NOISE" not in str(result["chunks"])
    assert "NOISE" not in prompts[0] and result["context_chars"] <= 500
    assert result["context_truncated"]


@pytest.mark.parametrize("bad", [True, "0.7", -1.0, 1.1, float("nan"), float("inf")])
def test_untyped_threshold_is_rejected_without_calling_model(service, model, bad):
    for run, multi in ((service.query, False), (service.multi_query, True)):
        result = run(**options(multi, bad))
        assert not result["success"] and result["error_code"] == "invalid_rerank_threshold"
    assert not model._model.batches


def test_strict_pool_applies_default_mmr_only_after_global_filter(service, monkeypatch):
    from app.application.dataset_rag import retrieval, retrieval_policy

    seen = []
    original = retrieval_policy.mmr_rerank

    def track(query, chunks, **kwargs):
        seen.append([chunk.score for chunk in chunks])
        return original(query, chunks, **kwargs)

    monkeypatch.setenv("XCAGI_KB_MMR_LAMBDA", "0.6")
    monkeypatch.setattr(retrieval, "mmr_rerank", track)
    monkeypatch.setattr(retrieval_policy, "mmr_rerank", track)
    result = service.multi_query(**options(True))
    assert_filtered(result)
    assert seen == [[0.95, 0.70]]


@pytest.mark.parametrize("multi", [False, True])
def test_auto_model_initialization_failure_is_not_an_empty_hit(service, monkeypatch, multi):
    from app.infrastructure.llm import embedding_service

    def unavailable(**kwargs):
        raise RuntimeError("model startup failed")

    monkeypatch.setenv("FHD_RERANK_AUTO", "1")
    monkeypatch.setattr(embedding_service, "get_default_embedding_service", lambda: None)
    monkeypatch.setattr(reranker, "get_default_reranker", unavailable)
    run = service.multi_query if multi else service.query
    result = run(**options(multi))
    assert result["success"] is False
    assert result["error_code"] == "rerank_unavailable"
    assert result["chunks"] == [] and not result.get("rerank_filter")


@pytest.mark.parametrize("threshold", [None, 0.70])
@pytest.mark.parametrize("requested,expected", [("售后", ["EQUAL"]), ("财务", [])])
def test_stream_matches_authoritative_tag_scope(
    service,
    model,
    trusted_actor,
    local_tools,
    monkeypatch,
    tmp_path,
    threshold,
    requested,
    expected,
):
    """Match the mounted sync route even when a stronger untagged document is in scope."""
    from app.application.agent_orchestrator import InMemoryAgentRunRepository
    from app.fastapi_routes import knowledge_v1

    actor = trusted_actor(user_id=7, tenant_id=7, permissions=["dataset.read"])
    repo = InMemoryAgentRunRepository()
    monkeypatch.setenv("XCAGI_TOOL_IDEMPOTENCY_PATH", str(tmp_path / "claims.sqlite"))
    monkeypatch.setattr(
        "app.application.agent_orchestrator.orchestrator.get_agent_run_repository", lambda: repo
    )
    monkeypatch.setattr("app.application.dataset_rag_app_service._dataset_rag_app_service", service)
    prompts = []

    async def answer(query, prompt):
        prompts.append(prompt)
        yield "退款 [1]"

    monkeypatch.setattr(
        "app.infrastructure.llm.knowledge_answer.get_kb_answer_stream", lambda: answer
    )
    for word, tags, region in (
        ("STRONG", ["渠道"], "西南"),
        ("EQUAL", ["售后"], "西南"),
        ("NOISE", ["售后"], "华东"),
    ):
        saved = service.ingest_document(
            dataset_id="tagged",
            document_id=word,
            source=f"{word}.md",
            tenant_id="7",
            text=f"退款政策 {word} 签收后申请退款。",
            access_context=READER,
            metadata={"tags": tags, "region": region},
        )
        assert saved["success"]
    app = FastAPI()
    app.include_router(knowledge_v1.router)
    path = "/api/knowledge/v1/datasets/tagged/query"
    payload = {
        "query": "退款政策",
        "tags": [requested],
        "metadata_filter": {"region": "西南"},
        "rerank_score_threshold": threshold,
    }
    with TestClient(app, headers=actor.headers) as client:
        direct = client.post(path, json={**payload, "include_answer": False})
        assert direct.status_code == 200, direct.text
        assert [r["metadata"]["document_id"] for r in direct.json()["chunks"]] == expected
        model._model.batches.clear()
        reply = client.post(path + "/stream", json=payload)
        assert reply.status_code == 200
        events = [
            json.loads(line[6:]) for line in reply.text.splitlines() if line.startswith("data: ")
        ]
    assert events[0]["success"]
    assert [r["metadata"]["document_id"] for r in events[0]["chunks"]] == expected
    assert len(events[-1]["citations"]) == len(expected)
    assert len(prompts) == len(expected)
    assert "STRONG" not in str(prompts) and "NOISE" not in str(prompts)
    if threshold is not None:
        assert len(model._model.batches) == len(expected)
        assert all("EQUAL" in text for batch in model._model.batches for text in batch)

@pytest.mark.parametrize("path", ["single", "multi"])
@pytest.mark.parametrize(
    "case, accepted",
    [
        ("metadata_source", False),
        ("source_url", False),
        ("ranking_channel", True),
        ("renumbered", True),
        ("document_id", True),
        ("qa_id", True),
        ("tenant", False),
        ("body", False),
        ("version", False),
        ("empty_url", True),
    ],
)
def test_legacy_anchor_source_identity(service, monkeypatch, path, case, accepted):
    from dataclasses import replace

    from app.application.dataset_rag.models import _chunk_to_dict
    from app.application.dataset_rag.retrieval import _current_hits
    from app.infrastructure.rag import RetrievedChunk

    old = RetrievedChunk(
        text="same",
        score=0.75,
        source="bm25",
        char_end=4,
        metadata={"tenant_id": "7", "source": "a", "document_version": 1},
        source_url="https://a.invalid",
    )
    current = replace(old, source="a", score=0, metadata=dict(old.metadata))
    if case == "metadata_source":
        current.metadata["source"] = "b"
    elif case == "source_url":
        current.source_url = "https://b.invalid"
    elif case == "renumbered":
        current.chunk_index = 9
    elif case in ("document_id", "qa_id"):
        old.metadata[case] = current.metadata[case] = "known"
        current.metadata["source"] = "renamed"
        current.source_url = "https://b.invalid"
    elif case == "tenant":
        current.metadata["tenant_id"] = "8"
    elif case == "body":
        current.text = "new!"
    elif case == "version":
        current.metadata["document_version"] = 2
    elif case == "empty_url":
        old.source_url = current.source_url = ""

    if path == "single":
        hits = _current_hits([old], [current])
        assert bool(hits) == accepted
        if accepted:
            assert hits[0].score == 0.75 and hits[0].source == "a"
    else:
        row = _chunk_to_dict(old, public=True)
        row["dataset_id"] = "a"
        monkeypatch.setattr(service._retrieval, "_current_scope", lambda *args: ([current], []))
        rows = service._retrieval.recheck_anchors(
            [row],
            tenants={"a": "7"},
            version="",
            metadata_filter=None,
            access_context=None,
        )
        assert bool(rows) == accepted
        if accepted:
            assert rows[0]["score"] == 0.75 and rows[0]["source"] == "a"
