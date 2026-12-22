"""Bounded shared retrieval keeps real host authority and honest evidence receipts."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Barrier, Event
from time import monotonic, sleep
from types import SimpleNamespace

import pytest

from app.application.ai_chat import chat_evidence
from app.application.ai_chat.dialogue_memory import enrich_model_messages
from app.application.dataset_rag import automatic_recall as recall
from app.application.dataset_rag_app_service import DatasetRagApplicationService
from app.application.task_conversation_store import task_conversation_store
from app.db.models.permission import Role
from app.db.models.user import Session as UserSession
from app.db.models.user import User
from app.domain.context.session_context import format_runtime_context_for_llm
from app.infrastructure.auth.dataset_access import dataset_access_context_from_request
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.test_application.test_dataset_query_pool import query_pool as query_pool

QUERY = "知识库标准流程是什么？"
INCOMPLETE = "不能将缺失证据解释为无匹配"


@pytest.fixture
def recall_host(trusted_actor, tmp_path, monkeypatch):
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("XCAGI_RAG_ENABLED", "1")
    actor = trusted_actor(tenant_id=70, permissions=["dataset.read", "dataset.write"])
    task_conversation_store.prepare_revision(session_id="pool-conversation", user_id=actor.user_id)
    access = dataset_access_context_from_request(actor.request)
    assert access.permissions >= {"dataset.read", "dataset.write"}
    service = DatasetRagApplicationService(
        storage_path=tmp_path / "pool-datasets.json",
        embedder=None,
        rebuild_workers_enabled=False,
        vector_index_backend_name="none",
    )
    datasets = [f"pool-{i:02}" for i in range(16)]
    for dataset in datasets:
        result = service.ingest_document(
            dataset_id=dataset,
            document_id="policy",
            source=dataset + ".md",
            text=f"标准流程 POOL-MARK-{dataset}：保留已批准的原始凭据。",
            tenant_id="70",
            access_context=access,
        )
        assert result["success"], result
    other = trusted_actor(tenant_id=71, permissions=["dataset.read", "dataset.write"])
    assert service.ingest_document(
        dataset_id="aaa-foreign",
        document_id="foreign-policy",
        source="foreign.md",
        text="标准流程 FOREIGN-TENANT-SECRET",
        tenant_id="71",
        access_context=dataset_access_context_from_request(other.request),
    )["success"]
    monkeypatch.setattr(
        "app.application.dataset_rag_app_service.get_dataset_rag_app_service", lambda: service
    )
    # Isolate unrelated personal/history collaborators; dataset authority and retrieval stay real.
    monkeypatch.setattr(
        "app.application.ai_chat.active_conversation.active_conversation_for", lambda *a, **kw: None
    )
    monkeypatch.setattr(
        "app.application.ai_chat.conversation_history.authorized_memory_context",
        lambda *a, **kw: None,
    )
    monkeypatch.setattr(
        "app.application.persy_memory_app_service.get_persy_memory_app_service",
        lambda: SimpleNamespace(query=lambda **kw: {"success": True, "memories": []}),
    )
    return SimpleNamespace(
        actor=actor,
        other=other,
        access=access,
        service=service,
        datasets=datasets,
        context={
            **actor.context,
            "local_user_id": str(actor.user_id),
            "session_id": "pool-conversation",
        },
    )


def invoke(host, caller):
    if caller == "chat":
        return chat_evidence.prepare_chat_evidence(host.actor.request, host.context, QUERY)
    return recall.goal_dataset_evidence(
        host.context, query=QUERY, selected=host.datasets[0] if caller == "goal_selected" else ""
    )


def revoke_host(host, change):
    if change == "document_acl":
        for dataset in host.datasets:
            changed = host.service.update_document_acl(
                dataset,
                "policy",
                acl={"deny_actors": [str(host.actor.user_id)]},
                access_context=host.access,
            )
            assert changed["success"], changed
        return
    with host.actor.factory.begin() as db:
        user = db.get(User, host.actor.user_id)
        if change == "session":
            db.delete(db.get(UserSession, host.actor.session_row_id))
        elif change == "permission":
            role = db.query(Role).filter_by(name=user.role).one()
            role.permissions = [p for p in role.permissions if p.code != "dataset.read"]
        elif change == "tenant":
            user.tenant_id = 71
        elif change == "disabled_user":
            user.is_active = False
        elif change == "session_owner":
            db.get(UserSession, host.actor.session_row_id).user_id = host.other.user_id
        else:
            raise AssertionError(f"unknown controlled authority change: {change}")


def assert_unavailable(result, caller):
    if caller == "chat":
        assert result["chat_knowledge_evidence"] == []
        assert result["chat_knowledge_incomplete"] is True
    else:
        assert len(result) == (1 if caller == "goal_selected" else 16)
        assert all(
            row["status"] == "unavailable" and not row["chunks"] and not row["citations"]
            for row in result
        )


@contextmanager
def held_workers():
    ready, gate = Barrier(5), Event()

    def hold():
        ready.wait(timeout=5)
        assert gate.wait(timeout=30), "controlled workers were not released"

    running = [recall.submit_dataset_query(hold) for _ in range(4)]
    try:
        ready.wait(timeout=5)
        yield
    finally:
        gate.set()
        for future in running:
            future.result(timeout=5)


def assert_incomplete_messages(result):
    assert result["_chat_evidence_authorized"] is True
    assert result["chat_knowledge_incomplete"] is True
    assert INCOMPLETE in format_runtime_context_for_llm(result)
    messages = enrich_model_messages([{"role": "user", "content": QUERY}], QUERY, result)
    assert INCOMPLETE in str(messages)


def test_original_host_chat_and_goal_preserve_catalog_and_evidence_limits(recall_host, query_pool):
    chat = invoke(recall_host, "chat")
    assert chat["chat_knowledge_dataset_ids"] == recall_host.datasets
    assert chat["chat_knowledge_incomplete"] is False
    assert len(chat["chat_knowledge_evidence"]) == 8
    assert all("POOL-MARK-" in item["text"] for item in chat["chat_knowledge_evidence"])
    assert "FOREIGN-TENANT-SECRET" not in str(chat)
    assert INCOMPLETE not in format_runtime_context_for_llm(chat)
    goal = invoke(recall_host, "goal")
    assert [row["dataset_id"] for row in goal] == recall_host.datasets
    assert all(row["status"] == "completed" for row in goal)
    assert sum(len(row["chunks"]) for row in goal) == 5
    assert all(c["document_id"] == "policy" for row in goal for c in row["citations"])
    assert "FOREIGN-TENANT-SECRET" not in str(goal)
    assert format_runtime_context_for_llm({"chat_knowledge_incomplete": True}) is None
    assert INCOMPLETE not in str(
        enrich_model_messages(
            [{"role": "user", "content": QUERY}],
            QUERY,
            {"chat_knowledge_incomplete": True},
        )
    )


def test_catalog_budget_reports_omitted_authorized_datasets(recall_host, query_pool, monkeypatch):
    from app.application.agent_orchestrator.run_models import AgentRun
    from app.application.agent_runtime.goal_admission import attach_context_evidence

    monkeypatch.setenv("XCAGI_KNOWLEDGE_DEFAULT_DATASET", "")
    tail = "pool-16"
    assert recall_host.service.ingest_document(
        dataset_id=tail,
        document_id="policy",
        source="tail.md",
        text="标准流程 POOL-MARK-TAIL：保留已批准的原始凭据。",
        tenant_id="70",
        access_context=recall_host.access,
    )["success"]

    chat = invoke(recall_host, "chat")
    assert chat["chat_knowledge_dataset_ids"] == recall_host.datasets
    assert_incomplete_messages(chat)
    assert chat["chat_knowledge_evidence"]
    assert "POOL-MARK-TAIL" not in str(chat["chat_knowledge_evidence"])
    assert "FOREIGN-TENANT-SECRET" not in str(chat)

    goal = invoke(recall_host, "goal")
    rows = [row for row in goal if row["source"] == "dataset_rag"]
    assert [row["dataset_id"] for row in rows] == recall_host.datasets
    assert all(row["status"] == "completed" for row in rows)
    assert goal[-1] == {
        "source": "dataset_catalog",
        "status": "unavailable",
        "omitted_count": 1,
    }
    run = AgentRun(user_id=str(recall_host.actor.user_id), message=QUERY)
    attach_context_evidence(
        run,
        {
            "digest": "catalog-coverage",
            "request": {"text": QUERY, "context_evidence": goal},
            "scope": {"tenant_id": "70"},
        },
    )
    marker = run.retrieval_calls[-1]
    assert marker.source == "dataset_catalog"
    assert marker.status == "failed"
    assert marker.metadata["omitted_count"] == 1
    assert not marker.chunks and not marker.citations

    selected = recall.goal_dataset_evidence(recall_host.context, query=QUERY, selected=tail)
    assert len(selected) == 1 and selected[0]["dataset_id"] == tail
    assert selected[0]["status"] == "completed"
    assert "POOL-MARK-TAIL" in str(selected[0]["chunks"])
    selected_chat = chat_evidence.prepare_chat_evidence(
        recall_host.actor.request, {**recall_host.context, "knowledge_dataset_id": tail}, QUERY
    )
    assert selected_chat["chat_knowledge_incomplete"] is False
    assert "POOL-MARK-TAIL" in str(selected_chat["chat_knowledge_evidence"])


def test_overlong_query_reports_truncation_and_suppresses_false_gaps(recall_host, query_pool):
    from app.application.agent_orchestrator.run_models import AgentRun
    from app.application.agent_runtime.goal_admission import attach_context_evidence

    tail_ds = recall_host.datasets[0]
    assert recall_host.service.ingest_document(
        dataset_id=tail_ds,
        document_id="tail-doc",
        source="tail-doc.md",
        text="查阅制度 TAILSKU-9988：专属尾词核验。",
        tenant_id="70",
        access_context=recall_host.access,
    )["success"]
    recorded_gaps: list[tuple[str, str, str]] = []
    orig_record = recall_host.service._record_query_gap
    recall_host.service._record_query_gap = lambda ds, q, tid: (
        recorded_gaps.append((ds, q, tid)) or orig_record(ds, q, tid)
    )

    # Boundary: 3999 / 4000 chars stay untruncated and complete normally.
    for size in (recall.AUTOMATIC_QUERY_CHAR_LIMIT - 1, recall.AUTOMATIC_QUERY_CHAR_LIMIT):
        exact = "查阅制度" + "甲" * (size - 4)
        assert len(exact) == size
        goal_ok = recall.goal_dataset_evidence(recall_host.context, query=exact, selected="")
        assert all(row["status"] == "completed" and not row.get("query_truncated") for row in goal_ok)

    # Over-limit: implicit multi-query marks truncation, records executed prefix, avoids false gaps.
    tail_suffix = "查阅制度 TAILSKU-9988 是什么？"
    overlong = "甲" * recall.AUTOMATIC_QUERY_CHAR_LIMIT + tail_suffix
    assert len(overlong) > recall.AUTOMATIC_QUERY_CHAR_LIMIT
    recorded_gaps.clear()

    goal_trunc = recall.goal_dataset_evidence(recall_host.context, query=overlong, selected="")
    assert len(goal_trunc) == len(recall_host.datasets)
    assert all(row["status"] == "unavailable" for row in goal_trunc)
    assert all(row["query_truncated"] is True for row in goal_trunc)
    assert all(row["query"] == overlong[: recall.AUTOMATIC_QUERY_CHAR_LIMIT] for row in goal_trunc)
    assert all(row["original_query_length"] == len(overlong) for row in goal_trunc)
    assert not recorded_gaps

    run = AgentRun(user_id=str(recall_host.actor.user_id), message=overlong)
    attach_context_evidence(
        run,
        {
            "digest": "trunc-receipt",
            "request": {"text": overlong, "context_evidence": goal_trunc},
            "scope": {"tenant_id": "70"},
        },
    )
    assert len(run.retrieval_calls) == len(recall_host.datasets)
    assert all(call.status == "failed" for call in run.retrieval_calls)
    assert all(call.error == "recall_query_truncated" for call in run.retrieval_calls)
    assert all(call.query == overlong[: recall.AUTOMATIC_QUERY_CHAR_LIMIT] for call in run.retrieval_calls)
    assert all(call.metadata["query_truncated"] is True for call in run.retrieval_calls)
    assert all(call.metadata["original_query_length"] == len(overlong) for call in run.retrieval_calls)

    # Chat path marks incomplete and suppresses false gaps when truncated.
    recorded_gaps.clear()
    chat_trunc = chat_evidence.prepare_chat_evidence(
        recall_host.actor.request, recall_host.context, overlong
    )
    assert chat_trunc["chat_knowledge_incomplete"] is True
    assert INCOMPLETE in format_runtime_context_for_llm(chat_trunc)
    assert not recorded_gaps

    # Explicit dataset selection on goal path keeps full query and finds tail keyword.
    selected_goal = recall.goal_dataset_evidence(
        recall_host.context, query=overlong, selected=tail_ds
    )
    assert len(selected_goal) == 1
    assert selected_goal[0]["status"] == "completed"
    assert not selected_goal[0].get("query_truncated")
    assert "TAILSKU-9988" in str(selected_goal[0]["chunks"])


def test_saturation_marks_both_original_callers_unavailable_and_recovers(recall_host, query_pool):
    invoked = []
    with held_workers():
        pending = [recall.submit_dataset_query(invoked.append, i) for i in range(16)]
        assert all(future.cancel() for future in pending)
        assert query_pool._work_queue.qsize() == 16
        chat = invoke(recall_host, "chat")
        assert_incomplete_messages(chat)
        assert chat["chat_knowledge_evidence"] == []
        goal = invoke(recall_host, "goal")
        assert len(goal) == 16
        assert all(row["status"] == "unavailable" and not row["chunks"] for row in goal)
        assert_unavailable(invoke(recall_host, "goal_selected"), "goal_selected")
        assert query_pool._work_queue.qsize() == 16
    # A marker enqueued after the cancelled wrappers observes their actual dequeue.
    query_pool.submit(lambda: None).result(timeout=5)
    assert invoked == []
    assert invoke(recall_host, "chat")["chat_knowledge_incomplete"] is False
    assert all(row["status"] == "completed" for row in invoke(recall_host, "goal"))
    assert invoke(recall_host, "goal_selected")[0]["chunks"]


def test_selected_goal_timeout_discards_late_knowledge(recall_host, query_pool, monkeypatch):
    started, release, finished = Event(), Event(), Event()

    def stalled(**kwargs):
        started.set()
        release.wait(timeout=recall._QUERY_TIMEOUT_SECONDS + 5)
        finished.set()
        return {"success": True, "chunks": [{"text": "late answer"}]}

    monkeypatch.setattr(recall_host.service, "query", stalled)
    try:
        result = invoke(recall_host, "goal_selected")
        assert started.is_set() and not finished.is_set()
        assert_unavailable(result, "goal_selected")
    finally:
        release.set()
    assert finished.wait(timeout=3)
    assert_unavailable(result, "goal_selected")


def test_partial_failure_and_empty_catalog_have_different_receipts(
    recall_host, query_pool, monkeypatch, tmp_path
):
    original = recall_host.service.query

    def fail_one(**kwargs):
        if kwargs["dataset_id"] == "pool-00":
            raise OSError("synthetic unavailable dataset")
        return original(**kwargs)

    monkeypatch.setattr(recall_host.service, "query", fail_one)
    partial = invoke(recall_host, "chat")
    assert_incomplete_messages(partial)
    assert partial["chat_knowledge_evidence"]
    assert all(item["dataset"] != "pool-00" for item in partial["chat_knowledge_evidence"])
    empty = DatasetRagApplicationService(
        storage_path=tmp_path / "empty.json",
        embedder=None,
        rebuild_workers_enabled=False,
        vector_index_backend_name="none",
    )
    monkeypatch.setattr(
        "app.application.dataset_rag_app_service.get_dataset_rag_app_service", lambda: empty
    )
    no_matches = invoke(recall_host, "chat")
    assert no_matches["chat_knowledge_incomplete"] is False
    assert no_matches["chat_knowledge_evidence"] == []
    assert invoke(recall_host, "goal") == []


@pytest.mark.parametrize("caller", ["chat", "goal", "goal_selected"])
@pytest.mark.parametrize(
    "revoke", ["session", "permission", "tenant", "disabled_user", "session_owner", "document_acl"]
)
def test_queued_original_queries_observe_revocation_before_reading(
    recall_host, query_pool, caller, revoke
):
    with ThreadPoolExecutor(max_workers=1) as caller_pool, held_workers():
        pending = caller_pool.submit(invoke, recall_host, caller)
        expected = 16 if caller == "chat" else 1
        until = monotonic() + 2
        while query_pool._work_queue.qsize() < expected and monotonic() < until:
            sleep(0.005)
        assert query_pool._work_queue.qsize() == expected
        revoke_host(recall_host, revoke)
    result = pending.result(timeout=5)
    if revoke != "document_acl":
        assert_unavailable(result, caller)
    elif caller == "chat":
        assert result["chat_knowledge_evidence"] == []
        assert result["chat_knowledge_incomplete"] is False
    else:
        assert len(result) == (1 if caller == "goal_selected" else 16)
        assert all(not row["chunks"] and not row["citations"] for row in result)
        assert {row["status"] for row in result} == {"completed"}


@pytest.mark.parametrize("caller", ["chat", "goal", "goal_selected"])
@pytest.mark.parametrize("revoke", ["session", "permission", "tenant", "document_acl"])
def test_completed_retrieval_is_not_published_after_authority_changes(
    recall_host, query_pool, monkeypatch, caller, revoke
):
    retrieved, release = Event(), Event()
    method = "multi_query" if caller == "goal" else "query"
    original = getattr(recall_host.service, method)
    captured = []

    def pause_after_real_retrieval(**kwargs):
        response = original(**kwargs)
        captured.append(response)
        retrieved.set()
        assert release.wait(timeout=5), "controlled retrieval was not released"
        return response

    monkeypatch.setattr(recall_host.service, method, pause_after_real_retrieval)
    with ThreadPoolExecutor(max_workers=1) as caller_pool:
        pending = caller_pool.submit(invoke, recall_host, caller)
        try:
            assert retrieved.wait(timeout=3)
            assert any(row.get("chunks") for row in captured)
            revoke_host(recall_host, revoke)
        finally:
            release.set()
        result = pending.result(timeout=5)
    assert_unavailable(result, caller)
    if caller == "chat" and revoke != "document_acl":
        assert "chat_knowledge_dataset_ids" not in result
        assert "chat_clearable_dataset_ids" not in result


def test_original_chat_bursts_keep_cancelled_work_bounded(recall_host, query_pool, monkeypatch):
    invoked = []
    original = recall_host.service.query

    def count_real_query(**kwargs):
        invoked.append(kwargs["dataset_id"])
        return original(**kwargs)

    monkeypatch.setattr(recall_host.service, "query", count_real_query)
    with held_workers():
        for callers in (1, 8, 16):
            with ThreadPoolExecutor(max_workers=callers) as clients:
                results = list(clients.map(lambda _: invoke(recall_host, "chat"), range(callers)))
            assert all(row["chat_knowledge_incomplete"] for row in results)
            assert all(not row["chat_knowledge_evidence"] for row in results)
            assert query_pool._work_queue.qsize() == 16
    query_pool.submit(lambda: None).result(timeout=5)
    assert invoked == []
    assert invoke(recall_host, "chat")["chat_knowledge_incomplete"] is False


@pytest.mark.parametrize("caller", ["goal", "goal_selected"])
def test_goal_short_parent_deadline_discards_late_retrieval(
    recall_host, query_pool, monkeypatch, caller
):
    from app.application.tool_execution_deadline import invocation_deadline

    started, release, finished = Event(), Event(), Event()

    def stalled(**kwargs):
        started.set()
        release.wait(timeout=5)
        finished.set()
        return {"success": True, "chunks": [{"text": "late answer"}]}

    method = "multi_query" if caller == "goal" else "query"
    monkeypatch.setattr(recall_host.service, method, stalled)
    try:
        with invocation_deadline(monotonic() + 1):
            result = invoke(recall_host, caller)
        assert started.is_set()
        assert not finished.is_set()
        assert_unavailable(result, caller)
    finally:
        release.set()
    assert finished.wait(timeout=3)


@pytest.mark.parametrize("caller", ["goal", "goal_selected"])
def test_goal_deadline_expiring_during_final_revision_is_unavailable(
    recall_host, query_pool, monkeypatch, caller
):
    from app.application.tool_execution_deadline import (
        invocation_deadline,
        remaining_invocation_seconds,
    )

    calls = 0

    def revision():
        nonlocal calls
        calls += 1
        if calls == 2:
            sleep(remaining_invocation_seconds(1) + 0.05)
        return (1, 1, 1, 1)

    method = "multi_query" if caller == "goal" else "query"
    monkeypatch.setattr(recall_host.service, method, lambda **kw: {"success": True})
    monkeypatch.setattr(recall_host.service, "recall_revision", revision)
    with invocation_deadline(monotonic() + 1):
        result = invoke(recall_host, caller)
    assert calls == 2
    assert_unavailable(result, caller)


def test_chat_short_parent_deadline_discards_late_retrieval(
    recall_host, query_pool, monkeypatch
):
    from app.application.tool_execution_deadline import invocation_deadline

    recall_host.context["knowledge_dataset_id"] = recall_host.datasets[0]
    started, release, finished = Event(), Event(), Event()

    def stalled(**kwargs):
        started.set()
        release.wait(timeout=5)
        finished.set()
        return {"success": True, "chunks": [{"text": "late answer"}]}

    monkeypatch.setattr(recall_host.service, "query", stalled)
    try:
        with invocation_deadline(monotonic() + 1):
            result = invoke(recall_host, "chat")
        assert started.is_set()
        assert not finished.is_set()
        assert_unavailable(result, "chat")
        assert "chat_knowledge_dataset_ids" not in result
        assert "chat_clearable_dataset_ids" not in result
    finally:
        release.set()
    assert finished.wait(timeout=3)


def test_chat_deadline_expiring_during_final_revision_is_unavailable(
    recall_host, query_pool, monkeypatch
):
    from app.application.tool_execution_deadline import (
        invocation_deadline,
        remaining_invocation_seconds,
    )

    recall_host.context["knowledge_dataset_id"] = recall_host.datasets[0]
    calls = 0

    def revision():
        nonlocal calls
        calls += 1
        if calls == 2:
            sleep(remaining_invocation_seconds(1) + 0.05)
        return (1, 1, 1, 1)

    monkeypatch.setattr(
        recall_host.service,
        "query",
        lambda **kw: {"success": True, "chunks": [{"text": "late answer"}]},
    )
    monkeypatch.setattr(recall_host.service, "recall_revision", revision)
    with invocation_deadline(monotonic() + 1):
        result = invoke(recall_host, "chat")
    assert calls == 2
    assert_unavailable(result, "chat")
    assert "chat_knowledge_dataset_ids" not in result
    assert "chat_clearable_dataset_ids" not in result


def test_goal_catalog_repository_lock_is_bounded(recall_host, query_pool, monkeypatch):
    monkeypatch.setattr(recall, "_QUERY_TIMEOUT_SECONDS", 1.0)
    entered = Event()
    status = recall_host.service.status

    def observe_status(**kwargs):
        entered.set()
        return status(**kwargs)

    monkeypatch.setattr(recall_host.service, "status", observe_status)
    with ThreadPoolExecutor(max_workers=1) as callers:
        with recall_host.service._repository.lock.thread_lock:
            pending = callers.submit(invoke, recall_host, "goal")
            assert entered.wait(timeout=3)
            assert pending.result(timeout=3) == [
                {"source": "dataset_catalog", "status": "unavailable"}
            ]
    monkeypatch.setattr(recall, "_QUERY_TIMEOUT_SECONDS", 4.0)
    assert all(row["status"] == "completed" for row in invoke(recall_host, "goal"))


@pytest.mark.parametrize("empty", [True, False])
def test_goal_expired_catalog_never_dispatches_query(
    recall_host, query_pool, monkeypatch, empty
):
    from app.application.tool_execution_deadline import remaining_invocation_seconds

    monkeypatch.setattr(recall, "_QUERY_TIMEOUT_SECONDS", 1.0)
    catalog = {} if empty else {recall_host.datasets[0]: {"document_count": 1}}
    dispatched = []

    def late_status(**kwargs):
        sleep(remaining_invocation_seconds(1) + 0.1)
        return {"success": True, "datasets": catalog}

    monkeypatch.setattr(recall_host.service, "status", late_status)
    monkeypatch.setattr(recall, "submit_dataset_query", dispatched.append)
    assert invoke(recall_host, "goal") == [
        {"source": "dataset_catalog", "status": "unavailable"}
    ]
    assert dispatched == []


def test_goal_catalog_and_query_share_one_budget(recall_host, query_pool, monkeypatch):
    monkeypatch.setattr(recall, "_QUERY_TIMEOUT_SECONDS", 1.0)
    dataset = recall_host.datasets[0]

    def status(**kwargs):
        sleep(0.6)
        return {"success": True, "datasets": {dataset: {"document_count": 1}}}

    def query(**kwargs):
        sleep(0.6)
        return {"success": True, "chunks": []}

    monkeypatch.setattr(recall_host.service, "status", status)
    monkeypatch.setattr(recall_host.service, "multi_query", query)
    result = invoke(recall_host, "goal")
    assert len(result) == 1 and result[0]["dataset_id"] == dataset
    assert result[0]["status"] == "unavailable"


@pytest.mark.parametrize("knowledge_query", [True, False])
def test_chat_catalog_repository_lock_is_bounded(
    recall_host, query_pool, monkeypatch, knowledge_query
):
    monkeypatch.setattr(chat_evidence, "_QUERY_TIMEOUT_SECONDS", 1.0)
    entered = Event()
    status = recall_host.service.status

    def observe_status(**kwargs):
        entered.set()
        return status(**kwargs)

    monkeypatch.setattr(recall_host.service, "status", observe_status)
    message = QUERY if knowledge_query else "你好"
    with ThreadPoolExecutor(max_workers=1) as callers:
        with recall_host.service._repository.lock.thread_lock:
            pending = callers.submit(
                chat_evidence.prepare_chat_evidence,
                recall_host.actor.request,
                recall_host.context,
                message,
            )
            assert entered.wait(timeout=3)
            result = pending.result(timeout=3)
            assert result["chat_knowledge_incomplete"] is True
            assert "chat_knowledge_dataset_ids" not in result
            assert "chat_clearable_dataset_ids" not in result
            if knowledge_query:
                assert result["chat_knowledge_evidence"] == []
    monkeypatch.setattr(chat_evidence, "_QUERY_TIMEOUT_SECONDS", 4.0)
    recovered = chat_evidence.prepare_chat_evidence(
        recall_host.actor.request, recall_host.context, message
    )
    assert recovered["chat_knowledge_dataset_ids"] == recall_host.datasets
    assert "persy-knowledge" in recovered["chat_clearable_dataset_ids"]
    if knowledge_query:
        assert recovered["chat_knowledge_incomplete"] is False


@pytest.mark.parametrize("empty", [True, False])
def test_chat_expired_catalog_never_dispatches_query(recall_host, query_pool, monkeypatch, empty):
    from app.application.tool_execution_deadline import remaining_invocation_seconds

    monkeypatch.setattr(chat_evidence, "_QUERY_TIMEOUT_SECONDS", 1.0)
    catalog = {} if empty else {recall_host.datasets[0]: {"document_count": 1}}
    dispatched = []
    submit = chat_evidence.submit_dataset_query

    def late_status(**kwargs):
        sleep(remaining_invocation_seconds(1) + 0.1)
        return {"success": True, "datasets": catalog}

    def observe_submit(*args, **kwargs):
        dispatched.append(args)
        return submit(*args, **kwargs)

    monkeypatch.setattr(recall_host.service, "status", late_status)
    monkeypatch.setattr(chat_evidence, "submit_dataset_query", observe_submit)
    result = invoke(recall_host, "chat")
    assert_unavailable(result, "chat")
    assert "chat_knowledge_dataset_ids" not in result
    assert dispatched == []


def test_chat_catalog_and_query_share_one_budget(recall_host, query_pool, monkeypatch):
    monkeypatch.setattr(chat_evidence, "_QUERY_TIMEOUT_SECONDS", 1.0)
    dataset = recall_host.datasets[0]
    started = Event()

    def status(**kwargs):
        sleep(0.6)
        return {"success": True, "datasets": {dataset: {"document_count": 1}}}

    def query(**kwargs):
        started.set()
        sleep(0.6)
        return {"success": True, "chunks": [{"text": "late answer"}]}

    monkeypatch.setattr(recall_host.service, "status", status)
    monkeypatch.setattr(recall_host.service, "query", query)
    result = invoke(recall_host, "chat")
    assert started.is_set()
    assert_unavailable(result, "chat")
    assert "chat_knowledge_dataset_ids" not in result
    assert "chat_clearable_dataset_ids" not in result


def test_chat_catalog_revocation_is_not_published(recall_host, query_pool, monkeypatch):
    status = recall_host.service.status
    dispatched = []
    submit = chat_evidence.submit_dataset_query

    def revoked_status(**kwargs):
        catalog = status(**kwargs)
        revoke_host(recall_host, "permission")
        return catalog

    def observe_submit(*args, **kwargs):
        dispatched.append(args)
        return submit(*args, **kwargs)

    monkeypatch.setattr(recall_host.service, "status", revoked_status)
    monkeypatch.setattr(chat_evidence, "submit_dataset_query", observe_submit)
    result = invoke(recall_host, "chat")
    assert_unavailable(result, "chat")
    assert "chat_knowledge_dataset_ids" not in result
    assert "chat_clearable_dataset_ids" not in result
    assert dispatched == []
