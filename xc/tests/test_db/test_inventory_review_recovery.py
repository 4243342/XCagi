"""A committed shortage survives a missed bus delivery and an unavailable first read."""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.application.agent_orchestrator import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.task_dispatcher import AgentTaskDispatcher
from app.application.agent_orchestrator.task_execution_sql_repository import (
    SQLAlchemyTaskExecutionRepository,
)
from app.application.employee_runtime import inventory_review
from app.db.models import (
    AgentRunRecord,
    AgentTaskRecord,
    Product,
    PurchaseOrder,
    Tenant,
    User,
    Warehouse,
)
from app.db.models.ai_employee import AiEmployeeProfile
from app.domain.context.current_request import tenant_scope
from app.domain.shared_services.inventory_service import InventoryService
from app.fastapi_routes.inventory import router
from tests.fixtures.backend_ci_isolation import set_enterprise_autonomy_level
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.test_db.test_inventory_source_observations import observer as observer


@pytest.fixture
def pending_shortages(trusted_actor, observer, monkeypatch):
    owner = trusted_actor(
        user_id=17,
        tenant_id=7,
        permissions=["tool.inventory.query_transactions", "tool.inventory.replenishment_suggest"],
    )
    with owner.factory.begin() as db:
        db.add(
            Tenant(id=7, code="stock-recovery", owner_user_id=17, plan_id="saas-permanent-standard")
        )
        db.add(
            User(
                id=185,
                username="ai-employee:stock-reviewer",
                password="!",
                role="ai_employee",
                is_active=True,
            )
        )
        db.add(AiEmployeeProfile(employee_id="stock-reviewer", user_id=185, owner_user_id=17))
    with tenant_scope(7), owner.factory.begin() as db:
        db.add(Product(id=21, name="review", min_stock=7, max_stock=20, is_active=1))
        db.add(Warehouse(id=21, name="warehouse", code="W"))
    runs = SQLAlchemyAgentRunRepository(session_factory=owner.factory, auto_create=False)
    monkeypatch.setattr(
        "app.application.agent_orchestrator.orchestrator.get_agent_run_repository", lambda: runs
    )
    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    set_enterprise_autonomy_level(owner, 4)
    app = FastAPI()
    app.include_router(router)
    api = TestClient(app)
    path = "/api/inventory/replenishment-review-duty"
    with tenant_scope(7):
        assert InventoryService().inventory_in(21, 21, 10)["success"]
    granted = api.put(
        path, headers=owner.headers, json={"employee_id": "stock-reviewer", "review_limit": 4}
    )
    assert granted.status_code == 200, granted.text
    with tenant_scope(7):
        assert InventoryService().inventory_out(21, 21, 5)["success"]
        first = observer[-1][1]["event_log_id"]
        assert InventoryService().inventory_out(21, 21, 1)["success"]
        second = observer[-1][1]["event_log_id"]

    return owner, runs, api, path, first, second


@pytest.mark.parametrize("completed", [0, 1])
def test_stop_during_inventory_check_keeps_the_unpublished_source(
    pending_shortages, monkeypatch, completed
):
    from threading import Event

    from app.application.tools.workflow_tools import dispatch

    owner, _, api, path, first, second = pending_shortages
    stopped = Event()
    cursor = {}
    reads = []
    check = dispatch.execute_registered_workflow_tool

    def stop_during_check(tool, action, params):
        result = check(tool, action, params)
        reads.append(params["source_event_log_id"])
        if len(reads) == completed + 1:
            stopped.set()
        return result

    with monkeypatch.context() as patch:
        patch.setattr(dispatch, "execute_registered_workflow_tool", stop_during_check)
        inventory_review.replay_inventory_reviews(cursor=cursor, stopped=stopped.is_set)
    assert reads == [first, second][: completed + 1]
    with owner.factory() as db:
        assert db.query(AgentTaskRecord).count() == completed
    assert api.get(path, headers=owner.headers).json()["duty"]["reviews_admitted"] == completed
    assert "appointment" not in cursor

    inventory_review.replay_inventory_reviews(cursor=cursor)
    inventory_review.replay_inventory_reviews()
    with owner.factory() as db:
        assert {row.task_id for row in db.query(AgentTaskRecord)} == {
            inventory_review._task_id(7, "", receipt) for receipt in (first, second)
        }
        assert db.query(AgentRunRecord).count() == 2
        assert db.query(PurchaseOrder).count() == 0
    assert api.get(path, headers=owner.headers).json()["duty"]["reviews_admitted"] == 2


def test_dispatcher_retries_one_failed_source_without_recharging_the_other(
    pending_shortages, monkeypatch
):
    owner, runs, api, path, first, second = pending_shortages
    calls = []
    original = inventory_review.consider_inventory_source

    def temporarily_unavailable(tenant, mod, receipt, transaction, *, stopped=None):
        calls.append(receipt)
        if calls == [first]:
            raise OSError("temporary inventory connection failure")
        return original(tenant, mod, receipt, transaction, stopped=stopped)

    monkeypatch.setattr(inventory_review, "consider_inventory_source", temporarily_unavailable)
    dispatcher = AgentTaskDispatcher(
        run_repository=runs,
        execution_repository=SQLAlchemyTaskExecutionRepository(session_factory=owner.factory),
    )
    recover = dispatcher._recover_outcome

    def only_inventory(kind, *args):
        if kind == "inventory_review":
            recover(kind, *args)

    monkeypatch.setattr(dispatcher, "_recover_outcome", only_inventory)

    def advance():
        dispatcher._recover_outcomes()
        scan = dispatcher._outcome_workers["inventory_review"]
        scan.thread.join(timeout=10)
        assert scan.outcome == "ok"
        return scan

    scan = advance()
    assert calls == [first, second]
    assert api.get(path, headers=owner.headers).json()["duty"]["reviews_admitted"] == 1
    advance()
    assert calls == [first, second]  # ordinary dispatcher polls do not rerun this scan
    scan.finished_at -= (
        31  # advance the existing recovery throttle without restarting the dispatcher
    )
    advance()
    assert calls == [first, second, first]
    scan.finished_at -= 31
    advance()
    assert calls == [first, second, first]
    assert api.get(path, headers=owner.headers).json()["duty"]["reviews_admitted"] == 2
    with owner.factory() as db:
        assert db.query(AgentRunRecord).count() == db.query(AgentTaskRecord).count() == 2
        task_ids = {row.task_id for row in db.query(AgentTaskRecord)}
        assert task_ids == {
            inventory_review._task_id(7, "", receipt) for receipt in (first, second)
        }
        assert db.query(PurchaseOrder).count() == 0
