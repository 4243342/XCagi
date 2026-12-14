"""Real file indexing, SQL observation and employee admission with the bus offline."""

import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.application.agent_orchestrator import SQLAlchemyAgentRunRepository
from app.application.local_file_access import indexer, service
from app.db.models import AgentRunRecord, AgentTaskRecord, NeuroEventLog, Tenant, User
from app.db.models.ai_employee import AiEmployeeProfile
from app.fastapi_routes.local_file_access import router
from app.infrastructure.tenant_scope import tenant_scope
from tests.fixtures.backend_ci_isolation import set_enterprise_autonomy_level
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.test_db.test_inventory_source_observations import observer as observer


@pytest.fixture
def desktop(trusted_actor, observer, tmp_path, monkeypatch):
    owner = trusted_actor(user_id=17, tenant_id=7, permissions=["dataset.read"])
    with owner.factory.begin() as db:
        db.add(Tenant(id=7, code="file-duty", owner_user_id=17, plan_id="saas-permanent-standard"))
        db.add(
            User(
                id=185,
                username="ai-employee:file-reviewer",
                password="!",
                role="ai_employee",
                is_active=True,
            )
        )
        db.add(AiEmployeeProfile(employee_id="file-reviewer", user_id=185, owner_user_id=17))
    runs = SQLAlchemyAgentRunRepository(session_factory=owner.factory, auto_create=False)
    monkeypatch.setattr(
        "app.application.agent_orchestrator.orchestrator.get_agent_run_repository", lambda: runs
    )
    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    set_enterprise_autonomy_level(owner, 4)
    monkeypatch.setattr("app.utils.deployment.is_desktop_mode", lambda: True)
    monkeypatch.setattr(
        "app.utils.device_system.device_identity.get_stable_device_id", lambda: "test-desktop"
    )
    monkeypatch.setattr(indexer, "request_purge", lambda *_: True)

    class Dataset:
        def delete_document(self, *args, **kwargs):
            return {"success": True}

        def ingest_document(self, **kwargs):
            return {"success": True, "document": {"document_id": kwargs["document_id"]}}

    monkeypatch.setattr(
        "app.application.dataset_rag_app_service.get_dataset_rag_app_service", Dataset
    )
    folder = tmp_path / "grant"
    folder.mkdir()
    grant = service.create_grant(owner_id=17, tenant=7, mode="folder", root_path=str(folder))
    app = FastAPI()
    app.include_router(router)
    owner.api = TestClient(app, headers=owner.headers)
    owner.grant = grant["id"]
    owner.url = f"/api/local-files/grants/{owner.grant}/review-duty"
    owner.doc = folder / "private-customer-name.txt"
    owner.sync = lambda: indexer._sync_grant(owner.grant, 17, 7)
    owner.assign = lambda **extra: owner.api.put(
        owner.url,
        json={
            "employee_id": "file-reviewer",
            "review_limit": 2,
            "valid_minutes": 30,
            **extra,
        },
    )
    with tenant_scope(7):
        yield owner


def test_no_replay_before_grant_and_one_review_per_change(desktop):
    d = desktop
    d.doc.write_text("old")
    d.sync()
    result = d.assign()
    assert result.status_code == 200, result.text
    from app.application.employee_runtime.file_review import replay_file_reviews

    replay_file_reviews()
    with d.factory() as db:
        assert db.query(AgentTaskRecord).count() == 0
    for total, text in enumerate(["sensitive first", "sensitive second version"], 1):
        d.doc.write_text(text)
        d.sync()
        indexer.reconcile_file_observations()
        replay_file_reviews()
        replay_file_reviews()
        with d.factory() as db:
            assert db.query(AgentTaskRecord).count() == total
            rows = db.query(AgentRunRecord).all()
            assert len(rows) == total
            for row in rows:
                assert "sensitive" not in row.payload_json and d.doc.name not in row.payload_json
                assert json.loads(row.payload_json)["status"] == "waiting_user"
        assert d.api.get(d.url).json()["duty"]["reviews_admitted"] == total
    d.doc.write_text("over budget")
    d.sync()
    replay_file_reviews()
    with d.factory() as db:
        assert db.query(AgentTaskRecord).count() == 2
        assert db.query(NeuroEventLog).filter_by(event_type=indexer.FILE_EVENT).count() == 4


@pytest.mark.parametrize(
    "reason",
    [
        "duty",
        "grant",
        "expired",
        "employee",
        "device",
        "level",
        "passive",
        "deleted",
        "error",
        "tenant",
    ],
)
def test_review_rechecks_live_authority_before_delivery(desktop, monkeypatch, reason):
    from datetime import timedelta

    from app.application.employee_runtime import file_review

    d = desktop
    response = d.assign()
    assert response.status_code == 200
    duty = response.json()["duty"]
    assert "session_row_id" not in duty
    assert d.assign().json()["duty"] == duty
    assert d.assign(review_limit=3).status_code == 409
    d.doc.write_text("unpublished content")
    d.sync()
    if reason == "duty":
        assert d.assign(review_limit=0, previous_generation=duty["generation"]).status_code == 200
    elif reason == "grant":
        service.revoke_grant(owner_id=17, tenant=7, grant_id=d.grant)
        assert not d.api.get(d.url).json()["duty"]["enabled"]
    elif reason == "expired":
        future = file_review.utc_now_naive() + timedelta(hours=1)
        monkeypatch.setattr(file_review, "utc_now_naive", lambda: future)
    elif reason == "employee":
        with d.factory.begin() as db:
            db.get(User, 185).is_active = False
    elif reason == "device":
        monkeypatch.setattr(
            "app.utils.device_system.device_identity.get_stable_device_id", lambda: "other-device"
        )
    elif reason == "passive":
        monkeypatch.setattr("app.node_role.passive_node_enabled", lambda: True)
    elif reason == "deleted":
        d.doc.unlink()
        d.sync()
    elif reason == "error":
        from app.db.models.local_file import LocalFileDocument

        with d.factory.begin() as db:
            db.query(LocalFileDocument).one().status = "error"
    elif reason == "tenant":
        with d.factory.begin() as db:
            db.get(Tenant, 7).is_active = False
    else:
        set_enterprise_autonomy_level(d, 3)
    file_review.replay_file_reviews()
    with d.factory() as db:
        assert db.query(AgentTaskRecord).count() == 0
    if reason == "tenant":
        assert d.api.get(d.url).status_code == 403
    else:
        assert d.api.get(d.url).json()["duty"]["reviews_admitted"] == 0


def test_file_review_generation_and_exact_content_only(desktop):
    import os

    from app.application.employee_runtime.file_review import replay_file_reviews, review_local_file

    d = desktop
    assert d.assign(employee_id="missing").status_code == 403
    first = d.assign().json()["duty"]
    d.doc.write_text("initial")
    d.sync()
    second = d.assign(previous_generation=first["generation"], review_limit=1).json()["duty"]
    assert first["generation"] != second["generation"]
    os.utime(d.doc, ns=(d.doc.stat().st_atime_ns, d.doc.stat().st_mtime_ns + 1_000_000_000))
    d.sync()
    replay_file_reviews()
    with d.factory() as db:
        assert db.query(AgentTaskRecord).count() == 0
    d.doc.write_text("real change")
    d.sync()
    replay_file_reviews()
    with d.factory() as db:
        run = json.loads(db.query(AgentRunRecord).one().payload_json)
        ctx = run["metadata"]["runtime_context"]
        params = run["steps"][0]["params"]
    assert review_local_file(ctx, params)["success"]
    assert not review_local_file(ctx, {"source_event_log_id": 1})["success"]
    d.assign(previous_generation=second["generation"], review_limit=0)
    assert not review_local_file(ctx, params)["success"]


def test_recovery_dispatcher_and_concurrent_consumers(desktop, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    from app.application.agent_orchestrator.task_dispatcher import AgentTaskDispatcher
    from app.application.agent_orchestrator.task_execution_sql_repository import (
        SQLAlchemyTaskExecutionRepository,
    )
    from app.application.employee_runtime.file_review import replay_file_reviews
    from app.application.tools.workflow_tools.dispatch import execute_registered_workflow_tool

    d = desktop
    assert d.assign().status_code == 200
    d.doc.write_text("new document")
    d.sync()
    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(lambda _: replay_file_reviews(), range(3)))
    with d.factory() as db:
        assert db.query(AgentTaskRecord).count() == 1
        run = json.loads(db.query(AgentRunRecord).one().payload_json)
        ctx = run["metadata"]["runtime_context"]
        params = run["steps"][0]["params"]
    assert execute_registered_workflow_tool(
        "dataset_rag", "review_local_file", {**params, "_runtime_context": ctx}
    )["success"]
    assert d.api.get(d.url).json()["duty"]["reviews_admitted"] == 1
    d.doc.write_text("updated document")
    d.sync()
    indexer.reconcile_file_observations()
    dispatcher = AgentTaskDispatcher(
        run_repository=SQLAlchemyAgentRunRepository(session_factory=d.factory, auto_create=False),
        execution_repository=SQLAlchemyTaskExecutionRepository(session_factory=d.factory),
    )
    real = dispatcher._recover_outcome

    def only_file(kind, *args):
        if kind == "file_review":
            real(kind, *args)

    monkeypatch.setattr(dispatcher, "_recover_outcome", only_file)
    dispatcher._recover_outcomes()
    scan = dispatcher._outcome_workers["file_review"]
    original = scan.thread
    original.join(timeout=10)
    assert scan.outcome == "ok"
    dispatcher._recover_outcomes()
    assert dispatcher._outcome_workers["file_review"].thread is original
    dispatcher.stop(timeout=2)
    with d.factory() as db:
        assert db.query(AgentTaskRecord).count() == 2
    assert d.api.get(d.url).json()["duty"]["reviews_admitted"] == 2


def test_failed_admission_rolls_back_quota_and_retries_original(desktop, monkeypatch):
    from app.application.employee_runtime import file_review

    d = desktop
    assert d.assign(review_limit=1).status_code == 200
    d.doc.write_text("recover this change")
    d.sync()
    claim = file_review.claim_file_review

    def interrupt(db, run):
        claim(db, run)
        db.flush()
        raise OSError("simulated interrupted commit")

    with monkeypatch.context() as patch:
        patch.setattr(file_review, "claim_file_review", interrupt)
        file_review.replay_file_reviews()
    assert d.api.get(d.url).json()["duty"]["reviews_admitted"] == 0
    with d.factory() as db:
        assert db.query(AgentTaskRecord).count() == 0
    indexer.reconcile_file_observations()
    file_review.replay_file_reviews()
    file_review.replay_file_reviews()
    with d.factory() as db:
        assert db.query(AgentTaskRecord).count() == 1
    assert d.api.get(d.url).json()["duty"]["reviews_admitted"] == 1


def test_cancelled_file_review_is_not_recreated_on_recovery(desktop):
    from app.application.agent_orchestrator import AgentOrchestrator
    from app.application.employee_runtime.file_review import replay_file_reviews

    d = desktop
    assert d.assign().status_code == 200
    d.doc.write_text("review once")
    d.sync()
    replay_file_reviews()
    with d.factory() as db:
        run_id = db.query(AgentRunRecord).one().run_id
    cancelled = AgentOrchestrator().cancel_run(run_id, requested_by="17")
    assert cancelled.status == "cancelled"
    indexer.reconcile_file_observations()
    replay_file_reviews()
    with d.factory() as db:
        assert db.query(AgentTaskRecord).count() == 1
        run = db.query(AgentRunRecord).one()
        assert run.run_id == run_id
        assert json.loads(run.payload_json)["status"] == "cancelled"
    assert d.api.get(d.url).json()["duty"]["reviews_admitted"] == 1


def test_file_review_stop_during_source_check_preserves_pending_receipt(desktop, monkeypatch):
    from threading import Event

    from app.application.employee_runtime import file_review

    d = desktop
    assert d.assign().status_code == 200
    d.doc.write_text("delayed check")
    d.sync()
    stopped = Event()
    check = file_review.review_local_file

    def stop_after_check(*args):
        result = check(*args)
        assert result["success"]
        stopped.set()
        return result

    cursor = {}
    with monkeypatch.context() as patch:
        patch.setattr(file_review, "review_local_file", stop_after_check)
        file_review.replay_file_reviews(cursor=cursor, stopped=stopped.is_set)
    assert stopped.is_set()
    with d.factory() as db:
        assert db.query(AgentTaskRecord).count() == 0
    assert d.api.get(d.url).json()["duty"]["reviews_admitted"] == 0
    assert "after" not in cursor
    file_review.replay_file_reviews(cursor=cursor)
    file_review.replay_file_reviews()
    with d.factory() as db:
        assert db.query(AgentTaskRecord).count() == 1
    assert d.api.get(d.url).json()["duty"]["reviews_admitted"] == 1


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("enabled", "false"),
        ("reviews_admitted", -1),
        ("reviews_admitted", False),
        ("reviews_admitted", 0.5),
        ("review_limit", True),
        ("review_limit", 1.5),
        ("review_limit", 2147483648),
    ],
)
def test_review_waits_for_original_budget_recovery(desktop, field, value):
    from app.application.employee_runtime import file_review

    d = desktop
    assert d.assign().status_code == 200
    d.doc.write_text("first revision")
    d.sync()
    storage = file_review._storage(7, 17, d.grant)
    with d.factory.begin() as db:
        row = file_review._record(db, storage)
        original = row.preference_value
        damaged = json.dumps({**json.loads(original), field: value})
        row.preference_value = damaged
    indexer.reconcile_file_observations()
    file_review.replay_file_reviews()
    with d.factory.begin() as db:
        assert db.query(AgentTaskRecord).count() == 0
        row = file_review._record(db, storage)
        assert row.preference_value == damaged
        row.preference_value = original
    file_review.replay_file_reviews()
    file_review.replay_file_reviews()
    with d.factory() as db:
        assert db.query(AgentTaskRecord).count() == 1
    assert d.api.get(d.url).json()["duty"]["reviews_admitted"] == 1


def test_invalid_budget_keeps_observation_only_and_rechecks_admitted_review(desktop):
    from app.application.employee_runtime import file_review

    d = desktop
    assert d.assign(review_limit=1).status_code == 200
    storage = file_review._storage(7, 17, d.grant)

    def set_count(count):
        with d.factory.begin() as db:
            row = file_review._record(db, storage)
            duty = json.loads(row.preference_value)
            row.preference_value = json.dumps({**duty, "reviews_admitted": count})

    set_count(-1)
    d.doc.write_text("observed without a usable budget")
    d.sync()
    set_count(0)
    file_review.replay_file_reviews()
    with d.factory() as db:
        assert db.query(NeuroEventLog).filter_by(event_type=indexer.FILE_EVENT).count() == 1
        assert db.query(AgentTaskRecord).count() == 0

    d.doc.write_text("next revision")
    d.sync()
    file_review.replay_file_reviews()
    with d.factory() as db:
        run = json.loads(db.query(AgentRunRecord).one().payload_json)
        context = run["metadata"]["runtime_context"]
        params = run["steps"][0]["params"]
    set_count(2)
    assert not file_review.review_local_file(context, params)["success"]
    set_count(1)
    assert file_review.review_local_file(context, params)["success"]
    file_review.replay_file_reviews()
    with d.factory() as db:
        assert db.query(AgentTaskRecord).count() == 1
