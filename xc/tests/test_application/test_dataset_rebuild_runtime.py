from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.application import dataset_rag_app_service as dataset_rag_module
from app.application.dataset_rag_app_service import (
    DatasetAccessContext,
    DatasetRagApplicationService,
)
from app.fastapi_routes.knowledge_v1 import router as knowledge_router
from app.infrastructure.rag.dataset_vector_index import (
    DatasetVectorPgIndex,
    DatasetVectorSQLiteIndex,
)
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.dataset_rag import (
    _admitted_job,
)
from tests.fixtures.dataset_rag import (
    dataset_client as dataset_client,
)
from tests.fixtures.dataset_rag import (
    dataset_http_actor as dataset_http_actor,
)
from tests.fixtures.dataset_rag import (
    make_dataset_service as make_dataset_service,
)
from tests.test_application.test_dataset_rag_component_boundaries import (
    _recheck_inline,
)
from tests.test_application.test_dataset_rag_component_boundaries import (
    verified_inline_ingest as verified_inline_ingest,
)


def test_knowledge_v1_dataset_routes_enforce_access_context(
    tmp_path: Path, dataset_http_actor, dataset_client, local_tools, trusted_actor
) -> None:
    client = dataset_client(dataset_http_actor)
    tenant_a_reader = dataset_client(
        trusted_actor(tenant_id=7, role="dataset-reader", permissions=["dataset.read"])
    )
    tenant_b_writer = dataset_client(
        trusted_actor(
            tenant_id=8, role="dataset-writer", permissions=["dataset.read", "dataset.write"]
        )
    )

    # Spawned tools and direct status routes must use the same real persisted store.
    with (
        patch.dict("os.environ", DATASET_RAG_STORE_PATH=str(tmp_path / "dataset_store.json")),
        patch.object(dataset_rag_module, "_dataset_rag_app_service", None),
    ):
        tenant_a = client.post(
            "/api/knowledge/v1/datasets/secure-route/documents",
            json={
                "text": "Tenant A route policy uses XCauto.",
                "source": "route-policy.md",
                "tenant_id": "7",
                "chunk_strategy": "fixed",
            },
        )
        tenant_b = tenant_b_writer.post(
            "/api/knowledge/v1/datasets/secure-route/documents",
            json={
                "text": "Tenant B route policy mentions DeepSeek.",
                "source": "route-policy.md",
                "tenant_id": "8",
                "chunk_strategy": "fixed",
            },
        )
        own_query = tenant_a_reader.post(
            "/api/knowledge/v1/datasets/secure-route/query",
            json={"query": "Which route policy model?", "top_k": 2},
        )
        cross_query = tenant_a_reader.post(
            "/api/knowledge/v1/datasets/secure-route/query",
            json={
                "query": "Which model does tenant B mention?",
                "tenant_id": "8",
            },
        )
        read_only_ingest = tenant_a_reader.post(
            "/api/knowledge/v1/datasets/secure-route/documents",
            json={"text": "denied", "source": "denied.md"},
        )
        own_ingest = client.post(
            "/api/knowledge/v1/datasets/secure-route/documents",
            json={"text": "Tenant A own write.", "source": "own.md"},
        )
        assert tenant_a.status_code == 200, tenant_a.text
        assert tenant_b.status_code == 200, tenant_b.text
        delete_cross = tenant_b_writer.delete(
            f"/api/knowledge/v1/datasets/secure-route/documents/{tenant_a.json()['document']['document_id']}",
        )
        status = tenant_a_reader.get("/api/knowledge/v1/datasets/secure-route/status")
    assert own_query.status_code == 200
    assert own_query.json()["success"] is True
    assert "XCauto" in own_query.json()["answer"]
    assert "DeepSeek" not in own_query.json()["answer"]
    assert cross_query.status_code == 200
    assert "DeepSeek" not in cross_query.text
    assert {row["document_id"] for row in cross_query.json()["citations"]} == {
        tenant_a.json()["document"]["document_id"]
    }
    assert read_only_ingest.json()["success"] is False
    assert read_only_ingest.status_code == 403
    assert read_only_ingest.json()["error_code"] == "tool_permission_denied"
    assert own_ingest.json()["document"]["tenant_id"] == "7"
    assert status.json()["document_count"] == 2
    assert status.json()["tenant_ids"] == ["7"]
    denied = delete_cross.json()
    assert delete_cross.status_code == 202, denied
    assert denied["success"] is False
    assert denied["error_code"] == "dataset_permission_denied"
    assert denied["requires_reconciliation"] is True


def test_knowledge_v1_dataset_version_ops_and_rebuild_routes(
    tmp_path: Path, dataset_http_actor, dataset_client, local_tools
) -> None:
    client = dataset_client(dataset_http_actor)

    # Spawned tools and direct status routes must use the same real persisted store.
    with (
        patch.dict("os.environ", DATASET_RAG_STORE_PATH=str(tmp_path / "dataset_store.json")),
        patch.object(dataset_rag_module, "_dataset_rag_app_service", None),
    ):
        first = client.post(
            "/api/knowledge/v1/datasets/route-versioned/documents",
            json={
                "text": "Route policy v1 says local model.",
                "source": "route-policy.md",
                "tenant_id": "7",
                "chunk_strategy": "fixed",
                "metadata": {"doc_type": "route_policy"},
            },
        )
        second = client.post(
            "/api/knowledge/v1/datasets/route-versioned/documents",
            json={
                "text": "Route policy v2 says XCauto model.",
                "source": "route-policy.md",
                "tenant_id": "7",
                "chunk_strategy": "fixed",
                "metadata": {"doc_type": "route_policy"},
            },
        )
        diff = client.post(
            "/api/knowledge/v1/datasets/route-versioned/versions/diff",
            json={
                "source": "route-policy.md",
                "tenant_id": "7",
                "from_version": "1",
                "to_version": "latest",
            },
        )
        rollback = client.post(
            "/api/knowledge/v1/datasets/route-versioned/versions/rollback",
            json={
                "source": "route-policy.md",
                "tenant_id": "7",
                "target_version": "1",
                "metadata": {"rollback_reason": "route test"},
            },
        )
        rebuild = client.post(
            "/api/knowledge/v1/datasets/route-versioned/index/rebuild",
            json={
                "tenant_id": "7",
                "metadata_filter": {"doc_type": "route_policy"},
                "background": False,
            },
        )
        assert rebuild.status_code == 200, rebuild.text
        job_id = rebuild.json()["job"]["job_id"]
        job_status = client.get(
            f"/api/knowledge/v1/datasets/route-versioned/index/rebuild/{job_id}"
        )

    assert first.status_code == 200
    assert second.status_code == 200
    assert first.json()["document"]["version"] == 1
    assert second.json()["document"]["version"] == 2
    assert diff.status_code == 200
    assert diff.json()["success"] is True
    assert any("XCauto" in line for line in diff.json()["added_lines"])
    assert rollback.status_code == 200
    assert rollback.json()["success"] is True
    assert rollback.json()["document"]["version"] == 3
    assert rebuild.status_code == 200
    assert rebuild.json()["job"]["status"] == "completed"
    assert job_status.status_code == 200
    assert job_status.json()["job"]["job_id"] == job_id


def test_knowledge_v1_dataset_rebuild_cancel_route(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    dataset_http_actor,
    dataset_client,
    make_dataset_service,
) -> None:
    client = dataset_client(dataset_http_actor)
    svc = make_dataset_service(rebuild_workers_enabled=False)
    # Earlier HTTP tests may have initialized a service backed by another store.
    # Both the real write getter and the read-only status path must use this test's service.
    previous = DatasetRagApplicationService(
        embedder=None, storage_path=tmp_path / "previous-store.json", rebuild_workers_enabled=False
    )
    assert previous.ingest_document(dataset_id="previous", text="Earlier dataset")["success"]
    monkeypatch.setattr(dataset_rag_module, "_dataset_rag_app_service", previous)

    with (
        patch.dict("os.environ", DATASET_RAG_STORE_PATH=str(tmp_path / "dataset_store.json")),
        patch.object(dataset_rag_module, "_dataset_rag_app_service", svc),
        # Keep the queue paused while exercising its HTTP admission/cancellation
        # contract. Host ownership and wake-up use real workers in the separate
        # HTTP/Agent lifecycle tests below; unrelated process startup must not
        # exhaust a fake embedding operation's bounded wait here.
        patch("app.domain.app_pure.dataset_rag_queue.ensure_host_worker") as wake_host,
    ):
        ingest = client.post(
            "/api/knowledge/v1/datasets/route-queue/documents",
            json={
                "text": "Route queue policy uses XCauto.",
                "source": "route-policy.md",
                "chunk_strategy": "fixed",
            },
        )
        rebuild = client.post(
            "/api/knowledge/v1/datasets/route-queue/index/rebuild",
            json={"background": True},
        )
        job = _admitted_job(client, rebuild)
        job_id = job["job_id"]
        cancelled = client.post(
            f"/api/knowledge/v1/datasets/route-queue/index/rebuild/{job_id}/cancel",
        )
        job_status = client.get(
            f"/api/knowledge/v1/datasets/route-queue/index/rebuild/{job_id}",
        )

    wake_host.assert_called_once_with()
    assert ingest.status_code == 200, ingest.text
    assert job["status"] == "queued"
    assert cancelled.status_code == 200
    assert cancelled.json()["success"] is True
    assert cancelled.json()["job"]["status"] == "cancelled"
    status = job_status.json()
    assert job_status.status_code == 200, status
    assert status["success"] is True, status
    assert status["job"]["job_id"] == job_id
    assert status["job"]["status"] == "cancelled"
    assert dataset_rag_module._dataset_rag_app_service is previous


@pytest.fixture
def verified_rebuild(verified_inline_ingest):
    from app.application.agent_orchestrator import AgentOrchestrator
    from app.application.workflow.workflow_types import PlanGraph, WorkflowNode

    actor, service, repo, _ = verified_inline_ingest
    orchestrator = AgentOrchestrator(repository=repo)
    run = orchestrator.start_run_from_plan(
        user_id=str(actor.user_id),
        message="Rebuild the approved dataset",
        plan=PlanGraph(
            plan_id="verified-rebuild",
            intent="rebuild",
            nodes=[
                WorkflowNode(
                    node_id="rebuild",
                    tool_id="dataset_rag",
                    action="rebuild_index",
                    params={"dataset_id": "verified", "background": False},
                )
            ],
        ),
        runtime_context=actor.context,
    )
    if run.status == "waiting_user":
        run = orchestrator.continue_run(
            run.run_id, approved_by=str(actor.user_id), runtime_context=actor.context
        )
    assert run.status == "completed", run.error
    assert run.tool_calls[0].output["job"]["status"] == "completed"
    return actor, service, repo, run


def test_rebuild_readback_is_pure_and_preserves_original_job(verified_rebuild, monkeypatch):
    import copy

    _actor, service, _repo, run = verified_rebuild
    original = copy.deepcopy(run.tool_calls[0].output)
    stored = service._storage_path.read_bytes()
    for target, method in (
        (service, "start_rebuild_index"),
        (service._repository, "_load_persisted_state"),
        (service._repository, "_persist_locked"),
        (service._vector, "_sync_vector_index_locked"),
    ):
        monkeypatch.setattr(target, method, lambda *args, **kwargs: pytest.fail("readback wrote"))
    report = _recheck_inline(run)
    assert report["accepted"] is True
    assert report["checks"][0]["evidence"]["scope"] == "rebuild_job_state"
    assert service._storage_path.read_bytes() == stored
    assert run.tool_calls[0].output == original and len(run.tool_calls) == 1


@pytest.mark.parametrize(
    "change", ["missing_claim", "tenant", "metadata_filter", "status", "read_permission"]
)
def test_rebuild_readback_rejects_changed_or_missing_authority(verified_rebuild, change):
    import copy
    import json
    import os
    import sqlite3

    actor, service, _repo, run = verified_rebuild
    original = copy.deepcopy(run.tool_calls[0].output)
    if change == "missing_claim":
        with sqlite3.connect(os.environ["XCAGI_TOOL_IDEMPOTENCY_PATH"]) as db:
            db.execute("delete from tool_idempotency")
    elif change == "read_permission":
        from app.db.models.permission import Role

        with actor.factory.begin() as db:
            role = db.query(Role).filter_by(name="knowledge-writer").one()
            role.permissions = [item for item in role.permissions if item.code != "dataset.read"]
    else:
        stored = json.loads(service._storage_path.read_text())
        job = stored["datasets"]["verified"]["rebuild_jobs"][original["job"]["job_id"]]
        if change == "tenant":
            job["tenant_id"] = "foreign"
        elif change == "metadata_filter":
            job["metadata_filter"] = {"source": "foreign"}
        else:
            job["status"] = "failed"
        service._storage_path.write_text(json.dumps(stored))
    stored = service._storage_path.read_bytes()
    report = _recheck_inline(run)
    assert report["accepted"] is False, report
    assert service._storage_path.read_bytes() == stored
    assert run.tool_calls[0].output == original and len(run.tool_calls) == 1


@pytest.mark.parametrize("borrow_original", [False, True])
def test_rebuild_admission_does_not_claim_completion_or_borrow_an_old_job(
    verified_rebuild, monkeypatch, borrow_original
):
    import copy

    from app.application.agent_orchestrator import AgentOrchestrator
    from app.application.workflow.workflow_types import PlanGraph, WorkflowNode

    actor, service, repo, original = verified_rebuild
    if borrow_original:
        monkeypatch.setattr(
            service,
            "start_rebuild_index",
            lambda **kwargs: copy.deepcopy(original.tool_calls[0].output),
        )
    monkeypatch.setattr("app.domain.app_pure.dataset_rag_queue.ensure_host_worker", lambda: None)
    orchestrator = AgentOrchestrator(repository=repo)
    run = orchestrator.start_run_from_plan(
        user_id=str(actor.user_id),
        message="Admit another rebuild",
        plan=PlanGraph(
            plan_id="new-rebuild-admission",
            intent="rebuild",
            nodes=[
                WorkflowNode(
                    node_id="admit",
                    tool_id="dataset_rag",
                    action="rebuild_index",
                    params={"dataset_id": "verified", "background": True},
                )
            ],
        ),
        runtime_context=actor.context,
    )
    if run.status == "waiting_user":
        run = orchestrator.continue_run(
            run.run_id, approved_by=str(actor.user_id), runtime_context=actor.context
        )
    report = run.tool_calls[0].metadata["verification"]
    if borrow_original:
        assert run.status == "blocked" and report["accepted"] is False
        assert report["code"] == "result_rebuild_identity_mismatch"
    else:
        assert run.status == "completed" and report["accepted"] is True
        evidence = report["checks"][0]["evidence"]
        assert evidence["scope"] == "task_admission"
        assert evidence["admission_verified"] is True
        assert evidence["business_effect_verified"] is False
        assert run.final_output["business_result"]["success"] is False
        assert (
            run.final_output["business_result"]["evidence"]["admitted_tasks"][0]["source"]
            == "dataset_rebuild_store"
        )


@pytest.mark.parametrize("entry", ["http", "agent"])
def test_rebuild_survives_tool_exit_and_is_owned_by_host(
    tmp_path, monkeypatch, entry, dataset_http_actor, dataset_client
) -> None:
    import multiprocessing
    import threading
    import time

    monkeypatch.setenv("DATASET_RAG_STORE_PATH", str(tmp_path / "host-datasets.json"))
    monkeypatch.setattr(dataset_rag_module, "_dataset_rag_app_service", None)
    client = dataset_client(dataset_http_actor)
    original_children = {p.pid for p in multiprocessing.active_children()}
    ingested = client.post(
        "/api/knowledge/v1/datasets/host-queue/documents",
        json={
            "text": "Host owns durable rebuild work.",
            "source": "host.md",
            "chunk_strategy": "fixed",
        },
    ).json()
    assert ingested["success"] is True, ingested
    assert ingested["document"]["tenant_id"] == str(dataset_http_actor.tenant_id)
    service = _host_service()
    started, release = threading.Event(), threading.Event()

    def embed(text):
        started.set()
        # This fixture spans two subsequent isolated tool calls, each with its
        # own deadline. Bound the whole scenario; finally always releases it.
        assert release.wait(60), "host rebuild did not receive release"
        return [float(len(text)), 1.0]

    service._embedder = embed
    rebuild_url = "/api/knowledge/v1/datasets/host-queue/index/rebuild"
    try:
        if entry == "http":
            first_job = _admitted_job(client, client.post(rebuild_url, json={"background": True}))
        else:
            host_reloaded = threading.Event()
            prepare_loaded_state = service._repository._prepare_loaded_state

            def observe_reload(state):
                prepare_loaded_state(state)
                host_reloaded.set()

            monkeypatch.setattr(service._repository, "_prepare_loaded_state", observe_reload)
            added = client.post(
                "/api/knowledge/v1/datasets/host-queue/documents",
                json={
                    "text": "Concurrent document",
                    "source": "another.md",
                    "chunk_strategy": "fixed",
                },
            ).json()
            assert added["success"] is True, added
            assert host_reloaded.wait(3), (
                "host snapshot refresh must not wait for the rebuild embedder"
            )
            assert not started.is_set()

            from app.application.agent_orchestrator.run_models import AgentStep
            from app.application.agent_orchestrator.tool_executor import AgentToolExecutor

            reply = AgentToolExecutor().execute_with_deadline(
                AgentStep(
                    node_id="direct-rebuild",
                    tool_id="dataset_rag",
                    action="rebuild_index",
                    params={"dataset_id": "host-queue", "background": True},
                ),
                runtime_context={**dataset_http_actor.context, "idempotency_key": "first-rebuild"},
                deadline_monotonic=time.monotonic() + 10,
            )
            first_job = reply["job"]
        assert first_job["status"] == "queued"
        assert started.wait(5)
        assert {p.pid for p in multiprocessing.active_children()} == original_children
        job_url = f"{rebuild_url}/{first_job['job_id']}"
        assert client.get(job_url).json()["job"]["status"] == "running"
        queued = _admitted_job(client, client.post(rebuild_url, json={"background": True}))
        assert queued["status"] == "queued"
        cancel_url = f"{rebuild_url}/{queued['job_id']}"
        assert client.post(cancel_url + "/cancel").json()["job"]["status"] == "cancelled"
        assert client.get(cancel_url).json()["job"]["status"] == "cancelled"
        release.set()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            job = client.get(job_url).json()["job"]
            if job["status"] == "completed":
                break
            time.sleep(0.02)
        assert job["status"] == "completed"
        assert job["worker_id"].split(":")[0] == str(__import__("os").getpid())
        reloaded = DatasetRagApplicationService(
            storage_path=tmp_path / "host-datasets.json", rebuild_workers_enabled=False
        )
        persisted = reloaded.get_rebuild_job("host-queue", job["job_id"])["job"]
        assert persisted["status"] == "completed"
        assert persisted["attempt_count"] == 1
    finally:
        release.set()
        from app.domain.app_pure.dataset_rag_queue import stop_host_workers

        assert stop_host_workers()


def test_rebuild_admission_waits_for_storage_within_the_tool_deadline(tmp_path):
    import sqlite3
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import closing

    from app.application.tool_execution_deadline import invocation_deadline

    path = tmp_path / "contended-rebuild.json"
    service = DatasetRagApplicationService(storage_path=path, rebuild_workers_enabled=False)
    access = DatasetAccessContext(
        actor_id="owner", tenant_id="tenant", permissions=frozenset({"dataset.write"})
    )
    seeded = service.ingest_document(
        dataset_id="contended", source="source.md", text="Durable rebuild", access_context=access
    )
    assert seeded["success"] is True, seeded
    held, release = threading.Event(), threading.Event()

    def hold_storage():
        with closing(sqlite3.connect(str(path) + ".lock.sqlite3")) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            held.set()
            release.wait(1.25)

    with ThreadPoolExecutor(max_workers=1) as executor:
        blocker = executor.submit(hold_storage)
        try:
            assert held.wait(3)
            with invocation_deadline(time.monotonic() + 5):
                result = service.start_rebuild_index(dataset_id="contended", access_context=access)
            assert result["success"] is True, result
            assert result["job"]["status"] == "queued"
        finally:
            release.set()
        blocker.result()


def test_host_rebuild_retries_initial_sqlite_busy(tmp_path, monkeypatch):
    import sqlite3
    import threading
    import time
    from contextlib import closing

    from app.domain.app_pure.dataset_rag_queue import ensure_host_worker, stop_host_workers

    storage = tmp_path / "retry-cold-host.json"
    monkeypatch.setenv("DATASET_RAG_STORE_PATH", str(storage))
    seed = DatasetRagApplicationService(storage_path=storage, rebuild_workers_enabled=False)
    access = DatasetAccessContext(
        actor_id="owner",
        tenant_id="tenant",
        permissions=frozenset({"dataset.read", "dataset.write"}),
    )
    seeded = seed.ingest_document(
        dataset_id="retry-cold-host",
        source="cold.md",
        text="Durable original rebuild.",
        chunk_strategy="fixed",
        access_context=access,
    )
    assert seeded["success"], seeded
    failed = threading.Event()

    def observe_initialization(*args, **kwargs):
        try:
            return DatasetRagApplicationService(*args, **kwargs)
        except sqlite3.OperationalError as exc:
            if getattr(exc, "sqlite_errorcode", 0) & 0xFF == sqlite3.SQLITE_BUSY:
                failed.set()
            raise

    monkeypatch.setattr(dataset_rag_module, "DatasetRagApplicationService", observe_initialization)
    try:
        with closing(sqlite3.connect(str(storage) + ".lock.sqlite3")) as blocker:
            blocker.execute("BEGIN IMMEDIATE")
            ensure_host_worker()
            assert failed.wait(5)
            blocker.rollback()
        reply = seed.start_rebuild_index(
            dataset_id="retry-cold-host", background=True, access_context=access
        )
        assert reply["success"], reply
        job = reply["job"]
        job_id = job["job_id"]
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            job = seed.get_rebuild_job("retry-cold-host", job_id, access_context=access)["job"]
            if job["status"] == "completed":
                break
            time.sleep(0.02)
        assert job["status"] == "completed"
        assert job["attempt_count"] == 1
    finally:
        assert stop_host_workers()


def _abandoned_rebuild_host(storage, ready):
    import threading

    service = DatasetRagApplicationService(storage_path=storage)
    service.ingest_document(
        dataset_id="recover-host",
        source="restart.md",
        text="Recover only dead owners.",
        chunk_strategy="fixed",
    )

    def blocked_embed(text):
        ready.set()
        threading.Event().wait(60)
        return [1.0]

    service._embedder = blocked_embed
    service.start_rebuild_index(dataset_id="recover-host", background=True)
    threading.Event().wait(60)


def test_rebuild_recovers_only_after_real_host_process_dies(tmp_path, monkeypatch):
    import multiprocessing
    import time

    storage = tmp_path / "recover.json"
    ctx = multiprocessing.get_context("spawn")
    ready = ctx.Event()
    host = ctx.Process(target=_abandoned_rebuild_host, args=(storage, ready))
    host.start()
    try:
        assert ready.wait(10)
        reader = DatasetRagApplicationService(storage_path=storage, rebuild_workers_enabled=False)
        job_id = next(iter(reader._datasets["recover-host"].rebuild_jobs))
        assert reader.get_rebuild_job("recover-host", job_id)["job"]["status"] == "running"
        host.terminate()
        host.join(5)
        assert not host.is_alive()
        monkeypatch.setenv("DATASET_RAG_STORE_PATH", str(storage))
        monkeypatch.setattr(dataset_rag_module, "_dataset_rag_app_service", None)
        replacement = _host_service()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            job = replacement.get_rebuild_job("recover-host", job_id)["job"]
            if job["status"] == "completed":
                break
            time.sleep(0.02)
        assert job["status"] == "completed"
        assert job["attempt_count"] == 2
        assert replacement.status("recover-host")["document_count"] == 1
    finally:
        if host.is_alive():
            host.terminate()
        host.join(5)
        from app.domain.app_pure.dataset_rag_queue import stop_host_workers

        assert stop_host_workers()


def _host_service():
    import os
    import time

    from app.domain.app_pure.dataset_rag_queue import _hosts, ensure_host_worker

    ensure_host_worker()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        holder = _hosts[os.environ.get("DATASET_RAG_STORE_PATH")][2]
        if holder:
            return holder[0]
        time.sleep(0.01)
    raise AssertionError("host consumer did not initialize")


def test_direct_agent_rebuild_wakes_host_without_waiting_for_cold_storage(
    tmp_path, monkeypatch, dataset_http_actor
):
    import threading
    import time

    from app.application.agent_orchestrator.run_models import AgentStep
    from app.application.agent_orchestrator.tool_executor import AgentToolExecutor
    from app.domain.app_pure.dataset_rag_queue import stop_host_workers

    storage = tmp_path / "cold-host.json"
    monkeypatch.setenv("DATASET_RAG_STORE_PATH", str(storage))
    seed = DatasetRagApplicationService(storage_path=storage, rebuild_workers_enabled=False)
    seed.ingest_document(
        dataset_id="cold-host",
        source="cold.md",
        text="Durable direct Agent job.",
        chunk_strategy="fixed",
        access_context=DatasetAccessContext(
            actor_id=str(dataset_http_actor.user_id),
            tenant_id=str(dataset_http_actor.tenant_id),
            permissions=frozenset({"dataset.read", "dataset.write"}),
        ),
    )
    entered, release = threading.Event(), threading.Event()

    def cold_storage(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        return DatasetRagApplicationService(*args, **kwargs)

    monkeypatch.setattr(dataset_rag_module, "DatasetRagApplicationService", cold_storage)
    try:
        reply = AgentToolExecutor().execute_with_deadline(
            AgentStep(
                node_id="cold",
                tool_id="dataset_rag",
                action="rebuild_index",
                params={"dataset_id": "cold-host", "background": True},
            ),
            runtime_context={**dataset_http_actor.context, "idempotency_key": "cold-rebuild"},
            deadline_monotonic=time.monotonic() + 10,
        )
        assert entered.is_set()
        assert not release.is_set()
        assert reply["job"]["status"] == "queued"
        release.set()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            reader = DatasetRagApplicationService(
                storage_path=storage, rebuild_workers_enabled=False
            )
            job = reader.get_rebuild_job("cold-host", reply["job"]["job_id"])["job"]
            if job["status"] == "completed":
                break
            time.sleep(0.02)
        assert job["status"] == "completed"
        assert job["attempt_count"] == 1
    finally:
        release.set()
        assert stop_host_workers()


@pytest.mark.parametrize("damage", [None, "missing", "json", "identity"])
def test_rebuild_status_reads_atomic_snapshot_without_writer_lock_or_repair(
    tmp_path, monkeypatch, damage
):
    import json
    import sqlite3

    path = tmp_path / "status.json"
    service = DatasetRagApplicationService(storage_path=path, rebuild_workers_enabled=False)
    access = DatasetAccessContext(
        tenant_id="reader", permissions=frozenset({"dataset.read", "dataset.write"})
    )
    service.ingest_document(dataset_id="status", text="synthetic status", access_context=access)
    reply = service.start_rebuild_index(dataset_id="status", background=True, access_context=access)
    job_id = reply["job"]["job_id"]
    before = path.read_bytes()

    def forbidden(*args, **kwargs):
        pytest.fail("status reads must not load, repair, persist, schedule or embed")

    for target, name in [
        (service._repository, "_load_persisted_state"),
        (service._repository, "_persist_locked"),
        (service._vector, "_sync_vector_index_locked"),
        (service._rebuild, "_schedule_rebuild_jobs"),
    ]:
        monkeypatch.setattr(target, name, forbidden)
    if damage == "missing":
        path.unlink()
    elif damage == "json":
        path.write_text("{")
    elif damage == "identity":
        raw = json.loads(before)
        raw["datasets"]["status"]["rebuild_jobs"][job_id]["dataset_id"] = "other"
        path.write_text(json.dumps(raw))
    observed = path.read_bytes() if path.exists() else None
    with sqlite3.connect(str(path) + ".lock.sqlite3") as writer:
        writer.execute("BEGIN IMMEDIATE")
        result = service.get_rebuild_job("status", job_id, access_context=access)
        if damage:
            assert result["success"] is False
            assert result["error_code"] == "dataset_rebuild_readback_unavailable"
            assert "job" not in result
        else:
            assert result["success"] is True
            assert result["job"] == reply["job"]
            other = DatasetAccessContext(tenant_id="other", permissions=frozenset({"dataset.read"}))
            assert (
                service.get_rebuild_job("status", job_id, access_context=other)["success"] is False
            )
            denied = DatasetAccessContext(tenant_id="reader", permissions=frozenset())
            assert (
                service.get_rebuild_job("status", job_id, access_context=denied)["success"] is False
            )
            assert (
                service.get_rebuild_job("status", "missing", access_context=access)["success"]
                is False
            )
    assert (path.read_bytes() if path.exists() else None) == observed


def _rebuild_status_snapshot(path):
    import json

    job = dataset_rag_module.DatasetRebuildJob(
        job_id="job",
        dataset_id="status",
        tenant_id="reader",
        status="running",
        worker_id="0:0:dead",
        attempt_count=1,
    ).to_dict()
    snapshot = {
        "version": 1,
        "datasets": {"status": {"dataset_id": "status", "rebuild_jobs": {"job": job}}},
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(snapshot), encoding="utf-8")
    return snapshot


@pytest.mark.parametrize("present", [False, True])
@pytest.mark.parametrize("default_path", [False, True])
def test_first_rebuild_status_http_get_never_initializes_or_repairs_storage(
    tmp_path, monkeypatch, present, default_path
):
    import sqlite3
    from contextlib import ExitStack

    from app.application.dataset_rag.repository import DatasetRepository
    from app.domain.app_pure.dataset_rag_queue import DatasetStateLock

    data = tmp_path / "new-data"
    path = data / "dataset_rag" / "datasets.json"
    if present:
        _rebuild_status_snapshot(path)
    monkeypatch.delenv("XCAGI_DATASET_RAG_STORE_PATH", raising=False)
    monkeypatch.setenv("XCAGI_DATA_DIR", str(data))
    if default_path:
        monkeypatch.delenv("DATASET_RAG_STORE_PATH", raising=False)
    else:
        monkeypatch.setenv("DATASET_RAG_STORE_PATH", str(path))
    monkeypatch.setattr(dataset_rag_module, "_dataset_rag_app_service", None)
    app = FastAPI()
    app.include_router(knowledge_router)
    client = TestClient(app)
    url = "/api/knowledge/v1/datasets/status/index/rebuild/job"
    def as_reader(tenant_id, permissions):
        access = DatasetAccessContext(tenant_id=tenant_id, permissions=frozenset(permissions))
        monkeypatch.setattr(
            "app.infrastructure.auth.dataset_access.dataset_access_context_from_request",
            lambda request: access,
        )

    as_reader("reader", {"dataset.read"})

    def forbidden(*args, **kwargs):
        pytest.fail("a status GET must not initialize, lock, recover, schedule or embed")

    with ExitStack() as stack:
        if present:
            writer = stack.enter_context(sqlite3.connect(str(path) + ".lock.sqlite3"))
            writer.execute("BEGIN IMMEDIATE")
        before = {
            p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()
        }
        for target, name in [
            (dataset_rag_module, "DatasetRagApplicationService"),
            (dataset_rag_module, "get_dataset_rag_app_service"),
            (dataset_rag_module, "get_default_embedder"),
            (dataset_rag_module, "_build_dataset_vector_index_backend"),
            (DatasetVectorSQLiteIndex, "__init__"),
            (DatasetVectorPgIndex, "__init__"),
            (DatasetStateLock, "__enter__"),
            (DatasetRepository, "_load_persisted_state"),
            (DatasetRepository, "_persist_locked"),
            (sqlite3, "connect"),
        ]:
            monkeypatch.setattr(target, name, forbidden)
        result = client.get(url)
        assert result.status_code == 200
        body = result.json()
        assert body["success"] is present
        if present:
            assert body["job"]["status"] == "running"  # Readback never recovers a dead owner.
            assert body["job"]["attempt_count"] == 1
            as_reader("other", {"dataset.read"})
            cross = client.get(url).json()
            assert cross["error_code"] == "dataset_permission_denied" and "job" not in cross
        else:
            assert body["error_code"] == "dataset_rebuild_readback_unavailable"
            assert not data.exists()
        monkeypatch.setattr(DatasetRepository, "read_rebuild_state", forbidden)
        as_reader("reader", set())
        denied = client.get(url).json()
        assert denied["error_code"] == "dataset_permission_denied" and "job" not in denied
        assert dataset_rag_module._dataset_rag_app_service is None
        after = {
            p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()
        }
        assert after == before


@pytest.mark.parametrize(
    "keys, value",
    [
        (("version",), 2),
        (("version",), True),
        (("datasets", "status", "dataset_id"), "other"),
        (("datasets", "status", "rebuild_jobs"), []),
        (("job_id",), "other"),
        (("dataset_id",), "other"),
        (("tenant_id",), 1),
        (("status",), []),
        (("status",), "unknown"),
        (("attempt_count",), float("inf")),
        (("attempt_count",), True),
        (("document_count",), -1),
        (("chunk_count",), 0.5),
        (("max_attempts",), 0),
        (("metadata_filter",), []),
        (("created_at",), None),
        (("updated_at",), ""),
    ],
)
def test_rebuild_status_rejects_corrupt_snapshot_without_fabricated_values(
    tmp_path, monkeypatch, keys, value
):
    import json

    path = tmp_path / "status.json"
    raw = _rebuild_status_snapshot(path)
    row = (
        raw
        if keys[0] in {"version", "datasets"}
        else raw["datasets"]["status"]["rebuild_jobs"]["job"]
    )
    for key in keys[:-1]:
        row = row[key]
    row[keys[-1]] = value
    path.write_text(json.dumps(raw).replace("Infinity", "1e999"), encoding="utf-8")
    before = path.read_bytes()
    monkeypatch.setenv("DATASET_RAG_STORE_PATH", str(path))
    monkeypatch.setattr(dataset_rag_module, "_dataset_rag_app_service", None)
    access = DatasetAccessContext(tenant_id="reader", permissions=frozenset({"dataset.read"}))
    result = dataset_rag_module.read_dataset_rebuild_job("status", "job", access_context=access)
    assert result["error_code"] == "dataset_rebuild_readback_unavailable" and "job" not in result
    assert path.read_bytes() == before


def test_rebuild_status_reads_latest_atomic_generation_without_refreshing_service(tmp_path):
    import json

    path = tmp_path / "status.json"
    service = DatasetRagApplicationService(
        storage_path=path, rebuild_workers_enabled=False, vector_index_backend_name="none"
    )
    raw = _rebuild_status_snapshot(path)
    assert service.get_rebuild_job("status", "job")["job"]["status"] == "running"
    raw["datasets"]["status"]["rebuild_jobs"]["job"]["status"] = "completed"
    temporary = path.with_suffix(".next")
    temporary.write_text(json.dumps(raw), encoding="utf-8")
    temporary.replace(path)
    assert service.get_rebuild_job("status", "job")["job"]["status"] == "completed"
    assert not service._datasets
