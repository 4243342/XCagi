"""知识库答案反馈（满意/不满意）测试。

覆盖：
- 记录反馈后汇总按 up/down 统计
- 租户隔离：非管理员只看到自己租户的反馈
- 非法 rating 明确失败
- 缺少 dataset.read 权限被拒
- HTTP 路由校验与转发
"""

from __future__ import annotations

import json
import logging
from dataclasses import replace
from unittest.mock import Mock

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from app.application.dataset_rag.models import DatasetAccessContext
from app.application.dataset_rag_app_service import DatasetRagApplicationService
from app.fastapi_routes.knowledge.access import _dataset_read_tenant_scope
from app.fastapi_routes.knowledge.read_views import DatasetViews
from app.fastapi_routes.knowledge.view_routes import DatasetViewRoutes


def _service(tmp_path) -> DatasetRagApplicationService:
    return DatasetRagApplicationService(
        storage_path=tmp_path / "datasets.json",
        embedder=None,
        rebuild_workers_enabled=False,
        vector_index_backend_name="none",
    )


def _ctx(tenant: str = "t1", *, permissions: frozenset[str] | None = None) -> DatasetAccessContext:
    return DatasetAccessContext(
        actor_id="alice",
        tenant_id=tenant,
        permissions=frozenset({"dataset.read"}) if permissions is None else permissions,
        is_admin=False,
    )


def _record(
    service: DatasetRagApplicationService,
    rating: str,
    *,
    tenant: str = "t1",
    query: str = "退款怎么处理",
    comment: str = "",
) -> dict:
    return service.record_feedback(
        dataset_id="kb-refund",
        rating=rating,
        query=query,
        answer="签收后七天内可申请退款。",
        comment=comment,
        citations=[{"source": "退款.md", "chunk_index": 0, "score": 0.91}],
        access_context=_ctx(tenant),
    )


def test_feedback_records_and_summarizes(tmp_path) -> None:
    service = _service(tmp_path)

    first = _record(service, "up")
    _record(service, "up", query="发票怎么开")
    _record(service, "down", comment="答非所问")
    summary = service.feedback_summary("kb-refund", access_context=_ctx())

    assert first["success"] is True
    assert first["feedback"]["rating"] == "up"
    assert first["feedback"]["citations"][0]["source"] == "退款.md"
    assert summary["total"] == 3
    assert summary["up"] == 2
    assert summary["down"] == 1
    assert summary["satisfaction"] == round(2 / 3, 4)
    assert summary["latest"] == []  # Source names alone cannot establish document authorization.
    review = service.feedback_summary(
        "kb-refund", access_context=_ctx(permissions=frozenset({"dataset.admin"}))
    )
    assert review["latest"][0]["comment"] == "答非所问"


def test_feedback_is_tenant_scoped(tmp_path) -> None:
    service = _service(tmp_path)
    _record(service, "up", tenant="t1")
    _record(service, "down", tenant="t2")

    t1 = service.feedback_summary("kb-refund", access_context=_ctx("t1"))
    t2 = service.feedback_summary("kb-refund", access_context=_ctx("t2"))

    assert (t1["total"], t1["up"], t1["down"]) == (1, 1, 0)
    assert (t2["total"], t2["up"], t2["down"]) == (1, 0, 1)


def test_feedback_rejects_unknown_rating(tmp_path) -> None:
    result = _record(_service(tmp_path), "meh")

    assert result["success"] is False
    assert "rating" in result["message"]


def test_feedback_requires_read_permission(tmp_path) -> None:
    service = _service(tmp_path)
    result = _record(service, "up")
    denied = service.record_feedback(
        dataset_id="kb-refund",
        rating="up",
        access_context=_ctx(permissions=frozenset()),
    )

    assert result["success"] is True
    assert denied["success"] is False
    assert denied["error_code"] == "dataset_permission_denied"


def test_feedback_routes_validate_and_forward() -> None:
    calls: list[tuple[str, object]] = []

    class _Views:
        def record_feedback(self, dataset_id: str, request: Request, payload) -> dict:
            calls.append(("post", payload))
            return {"success": True, "dataset_id": dataset_id, "rating": payload.rating}

        def feedback_summary(self, dataset_id: str, request: Request, *, limit: int = 20) -> dict:
            calls.append(("get", limit))
            return {"success": True, "dataset_id": dataset_id, "total": 0}

    routes = DatasetViewRoutes(views=lambda: _Views())
    app = FastAPI()
    app.include_router(routes.router)
    client = TestClient(app, raise_server_exceptions=False)

    saved = client.post(
        "/datasets/kb-refund/feedback",
        json={"rating": "down", "query": "退款", "citations": [{"source": "退款.md"}]},
    )
    invalid = client.post("/datasets/kb-refund/feedback", json={"rating": "meh"})
    summary = client.get("/datasets/kb-refund/feedback", params={"limit": 5})

    assert saved.status_code == 200
    assert saved.json()["rating"] == "down"
    assert calls[0][1].citations[0]["source"] == "退款.md"
    assert invalid.status_code == 422
    assert summary.status_code == 200
    assert calls[-1] == ("get", 5)


def test_full_feedback_store_only_replaces_the_current_tenants_oldest(tmp_path, monkeypatch):
    from app.application.dataset_rag import feedback

    monkeypatch.setattr(feedback, "_MAX_RECORDS_PER_DATASET", 2)
    service = _service(tmp_path)
    assert _record(service, "up", tenant="a")["success"]
    assert _record(service, "up", tenant="b")["success"]
    assert _record(service, "down", tenant="b")["success"]
    path = tmp_path / "dataset_feedback.json"
    previous = path.read_bytes()
    result = _record(service, "down", tenant="c")
    assert result["success"] is False and "capacity" in result["message"]
    assert "feedback" not in result and path.read_bytes() == previous

    service = _service(tmp_path)
    assert service.feedback_summary("kb-refund", access_context=_ctx("a"))["up"] == 1
    assert service.feedback_summary("kb-refund", access_context=_ctx("b"))["down"] == 1
    assert service.feedback_summary("kb-refund", access_context=_ctx("c"))["total"] == 0


def test_feedback_details_require_current_sources_after_restart(tmp_path):
    service = _service(tmp_path)
    reader = _ctx()
    editor = _ctx(permissions=frozenset({"dataset.read", "dataset.write"}))
    reviewer = _ctx(permissions=frozenset({"dataset.admin"}))
    principals = {
        "author": reader,
        "peer": replace(reader, actor_id="bob"),
        "reviewer": reviewer,
        "outside": _ctx("other"),
        "outside-reviewer": replace(reviewer, tenant_id="other"),
    }
    view = DatasetViews(
        service=lambda: service,
        access=lambda request: principals[request.headers["subject"]],
        tenant_scope=_dataset_read_tenant_scope,
        memories=Mock(),
        dataset_id="kb",
        logger=logging.getLogger(__name__),
    )
    app = FastAPI()
    app.include_router(DatasetViewRoutes(views=lambda: view).router)
    documents = []
    for source in ("first", "second"):
        stored = service.ingest_document(
            dataset_id="kb",
            source=source,
            text=source + " document",
            access_context=editor,
            metadata={"acl": {"allow_actors": ["alice"]}},
        )
        assert stored["success"]
        documents.append(stored["document"]["document_id"])
    with TestClient(app) as client:
        path = "/datasets/kb/feedback"

        def latest(subject):
            response = client.get(path, headers={"subject": subject})
            assert response.status_code == 200
            return response.json()

        saved = client.post(
            path,
            headers={"subject": "author"},
            json={
                "rating": "up",
                "answer": "synthetic combined result",
                "comment": "synthetic quality note",
                "citations": [{"document_id": doc_id} for doc_id in documents],
            },
        )
        assert saved.status_code == 200 and saved.json()["success"]
        assert latest("author")["latest"][0]["answer"] == "synthetic combined result"
        assert latest("peer")["latest"] == []
        assert latest("outside")["total"] == latest("outside-reviewer")["total"] == 0
        assert latest("reviewer")["up"] == 1
        assert service.update_document_acl(
            "kb",
            documents[1],
            acl={"deny_actors": ["alice"]},
            access_context=reviewer,
        )["success"]
        service = _service(tmp_path)
        denied = latest("author")
        assert denied["up"] == 1 and denied["latest"] == []
        assert "synthetic" not in json.dumps(denied)
        assert latest("reviewer")["latest"][0]["answer"] == "synthetic combined result"
        # Reopening the file proves the raw review survived the narrower read.
        persisted = json.loads((tmp_path / "dataset_feedback.json").read_text())
        assert persisted["datasets"]["kb"][0]["source_document_ids"] == documents


def test_legacy_feedback_without_document_id_is_aggregate_only_for_its_author(tmp_path):
    service = _service(tmp_path)
    assert _record(service, "up", comment="private legacy note")["success"]
    path = tmp_path / "dataset_feedback.json"
    payload = json.loads(path.read_text())
    del payload["datasets"]["kb-refund"][0]["source_document_ids"]
    path.write_text(json.dumps(payload))
    snapshot = path.read_bytes()
    service = _service(tmp_path)
    summary = service.feedback_summary("kb-refund", access_context=_ctx())
    assert summary["up"] == 1 and summary["latest"] == []
    assert path.read_bytes() == snapshot


@pytest.mark.parametrize(
    "bad",
    [False, True, {}, {"x": 1}, [], [1], 10**400, "1e500", "NaN", "-Infinity", "invalid"],
)
def test_feedback_score_http_rejects_whole_invalid_record_and_recovers(tmp_path, bad):
    service = _service(tmp_path)
    view = DatasetViews(
        service=lambda: service,
        access=lambda request: _ctx(),
        tenant_scope=_dataset_read_tenant_scope,
        memories=Mock(),
        dataset_id="kb",
        logger=logging.getLogger(__name__),
    )
    app = FastAPI()
    app.include_router(DatasetViewRoutes(views=lambda: view).router)
    url = "/datasets/kb/feedback"
    path = tmp_path / "dataset_feedback.json"
    with TestClient(app, raise_server_exceptions=False) as client:
        accepted = client.post(
            url,
            json={
                "rating": "up",
                "citations": [
                    {},
                    {"score": None},
                    {"score": ""},
                    {"score": "0.89"},
                    {"score": 0.25},
                    {"score": 1},
                ],
            },
        )
        rows = accepted.json()["feedback"]["citations"]
        assert [row["score"] for row in rows] == [0.0, 0.0, 0.0, 0.89, 0.25, 1.0]
        before = path.read_bytes()
        failed = client.post(
            url, json={"rating": "down", "citations": [{"score": 1}, {"score": bad}]}
        )
        assert failed.status_code == 200
        assert failed.json()["success"] is False
        assert "score" in failed.json()["message"]
        assert path.read_bytes() == before
        assert client.post(url, json={"rating": "down"}).json()["success"] is True
        service = _service(tmp_path)
        summary = client.get(url).json()
        assert (summary["total"], summary["up"], summary["down"]) == (2, 1, 1)
        assert service.feedback_summary("kb", access_context=_ctx("other"))["total"] == 0


@pytest.mark.parametrize("score", [float("nan"), float("inf"), float("-inf")])
def test_feedback_rejects_nonfinite_scores_after_access_check(tmp_path, score):
    service = _service(tmp_path)
    request = {"dataset_id": "kb", "rating": "down", "citations": [{"score": score}]}
    denied = service.record_feedback(**request, access_context=_ctx(permissions=frozenset()))
    assert denied["error_code"] == "dataset_permission_denied"
    invalid = service.record_feedback(**request, access_context=_ctx())
    assert invalid["success"] is False and "score" in invalid["message"]
    assert not (tmp_path / "dataset_feedback.json").exists()
