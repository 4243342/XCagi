"""Registered inventory writes use one enterprise ledger and preserve archived Mod stores."""

import copy
import multiprocessing
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import sessionmaker

import app.db as db_mod
from app.application.agent_orchestrator.result_verification import verify_step_result
from app.application.agent_orchestrator.run_models import AgentRun, AgentStep
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.task_background import (
    apply_approved_step,
    task_execution_context,
)
from app.application.agent_orchestrator.task_execution_sql_repository import (
    SQLAlchemyTaskExecutionRepository,
)
from app.application.agent_orchestrator.tool_executor import AgentToolExecutor
from app.application.workflow.workflow_types import PlanGraph, WorkflowNode, plan_to_dict
from app.db.db_base import Base
from app.db.models import InventoryLedger, InventoryTransaction, Product, StorageLocation, Warehouse
from app.db.models.permission import Permission, Role
from app.db.models.user import Session as UserSession
from app.db.models.user import User
from app.domain.shared_services.inventory_service import InventoryService
from app.infrastructure.auth.agent_mod_scope import (
    bind_agent_actor_scope,
    bind_agent_mod_scope,
)
from app.infrastructure.tenant_scope import current_tenant_id, tenant_scope
from app.request_active_mod_ctx import get_request_active_mod_id
from app.utils.time import utc_now_naive


def _inbound_request():
    return {
        "node_id": "stock",
        "tool_id": "inventory",
        "action": "stock_in",
        "params": {"model_number": "A100", "warehouse_name": "same warehouse", "quantity": 50},
    }


def _stock_in(context):
    assert current_tenant_id() is None
    assert get_request_active_mod_id() == ""
    step = AgentStep(**_inbound_request())
    result = AgentToolExecutor().execute(step, runtime_context=context)
    assert current_tenant_id() is None
    assert get_request_active_mod_id() == ""
    return result


def _child_stock_in(context, results):
    # Use the same configured file databases, without the parent pytest DB manager.
    db_mod._get_test_db_manager = lambda: None
    results.put(_stock_in(context))


def _child_dispatch(run_id, results):
    from app.application.agent_orchestrator.task_dispatcher import AgentTaskDispatcher

    db_mod._get_test_db_manager = lambda: None
    runs = SQLAlchemyAgentRunRepository()
    queue = SQLAlchemyTaskExecutionRepository()
    dispatcher = AgentTaskDispatcher(run_repository=runs, execution_repository=queue, max_workers=1)
    dispatcher.start()
    try:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            execution = queue.get(run_id)
            if execution.state in {"succeeded", "failed", "blocked", "rejected", "cancelled", "timed_out"}:
                run = runs.get(run_id)
                assert run is not None
                expected_run_state = (
                    "completed" if execution.state == "succeeded" else execution.state
                )
                assert run.status == expected_run_state
                output = run.tool_calls[-1].output if run.tool_calls else {}
                denial = next(
                    (
                        event.data
                        for event in reversed(run.events)
                        if event.event_type == "workflow.plan_audit_rejected"
                    ),
                    {},
                )
                if execution.state == "blocked" and not run.tool_calls:
                    assert denial.get("execution_started") is False
                results.put(
                    {
                        "success": execution.state == "succeeded",
                        "state": execution.state,
                        "recovery_count": execution.recovery_count,
                        "error_code": (output or {}).get("error_code")
                        or denial.get("error_code", ""),
                    }
                )
                return
            time.sleep(0.03)
        raise AssertionError("dispatcher did not persist terminal state")
    finally:
        dispatcher.stop(timeout=5)


def _child_claim_and_exit(run_id):
    db_mod._get_test_db_manager = lambda: None
    claimed = SQLAlchemyTaskExecutionRepository().claim("departed-worker", lease_seconds=60)
    assert claimed is not None and claimed.run_id == run_id
    # Exit without finishing ownership or starting the business step.


def _inventory_scope(tmp_path, monkeypatch):
    archive = tmp_path / "archived"
    archive.mkdir()
    urls = {
        "host": f"sqlite:///{tmp_path / 'enterprise.db'}",
        "archived_a": f"sqlite:///{archive / 'a.db'}",
        "archived_b": f"sqlite:///{archive / 'b.db'}",
    }
    monkeypatch.setenv("XCAGI_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("DATABASE_URL", urls["host"])
    monkeypatch.setenv("XCAGI_DESKTOP_MODE", "0")
    monkeypatch.setenv("XCAGI_TOOL_IDEMPOTENCY_PATH", str(tmp_path / "stock-claims.sqlite"))
    monkeypatch.setattr(db_mod, "_get_test_db_manager", lambda: None)
    monkeypatch.setattr("app.http.request_context.get_current_http_request", lambda: None)
    engines = {name: db_mod._get_engine_for_url(url) for name, url in urls.items()}
    factories = {name: sessionmaker(bind=engine) for name, engine in engines.items()}
    for name, engine in engines.items():
        Base.metadata.create_all(engine)
        with tenant_scope(1), factories[name].begin() as db:
            db.add(Product(name="same product", model_number="A100"))
            db.add(Warehouse(code="MAIN", name="same warehouse", status="active"))
    with factories["host"].begin() as db:
        db.add(
            Role(
                name="inventory-owner",
                permissions=[
                    Permission(code=code, name=code)
                    for code in (
                        "tool.inventory.stock_in",
                        "tool.inventory.stock_out",
                        "tool.inventory.transfer",
                        "tool.inventory.query_transactions",
                        "approval.workflow",
                    )
                ],
            )
        )
        db.add(
            User(
                id=1,
                username="owner",
                password="unused",
                is_active=True,
                tenant_id=1,
                role="inventory-owner",
                tier="enterprise",
            )
        )
        db.flush()
        db.add(
            UserSession(
                session_id="private-session",
                user_id=1,
                expires_at=utc_now_naive() + timedelta(hours=1),
                entitled_mod_ids_json='["private-a"]',
            )
        )
    binding = bind_agent_mod_scope(session_id="private-session", user_id="1", mod_id="private-a")

    context = {
        "user_id": "1",
        "actor_id": "1",
        "tenant_id": "1",
        "mod_id": "private-a",
        "_mod_authorization": binding,
        "_actor_authorization": bind_agent_actor_scope(
            session_id="private-session",
            user_id="1",
            execution_tenant_id="1",
            mod_id="private-a",
        ),
    }
    return engines, factories, context


def test_unreconciled_mod_database_preserves_enterprise_and_legacy_stock(tmp_path, monkeypatch):
    from app.infrastructure.db.mod_database_url import UnreconciledModDatabase

    engines, factories, context = _inventory_scope(tmp_path, monkeypatch)
    try:
        with tenant_scope(1), factories["archived_a"].begin() as db:
            db.add(
                InventoryLedger(
                    tenant_id=1,
                    product_id=1,
                    warehouse_id=1,
                    quantity=37,
                    available_quantity=37,
                    reserved_quantity=0,
                )
            )
        context["idempotency_key"] = "inventory-background:unreconciled-stock-in"
        monkeypatch.setenv("XCAGI_MOD_DATABASE_URL_PRIVATE_A", str(engines["archived_a"].url))
        with pytest.raises(UnreconciledModDatabase):
            db_mod.database_url_for_active_extension(str(engines["host"].url))
        with ThreadPoolExecutor(max_workers=1) as pool:
            with pytest.raises(UnreconciledModDatabase):
                pool.submit(_stock_in, context).result(timeout=20)
        for name, factory in factories.items():
            with tenant_scope(1), factory() as db:
                assert db.query(InventoryTransaction).count() == 0
                levels = [
                    (row.quantity, row.available_quantity) for row in db.query(InventoryLedger)
                ]
                assert levels == ([(37, 37)] if name == "archived_a" else [])
    finally:
        for engine in engines.values():
            engine.dispose()


@pytest.mark.parametrize("worker_kind", ["thread", "process", "dispatcher", "dispatcher_recovery"])
def test_real_inventory_writes_only_authorized_mod_and_rechecks_revocation(
    tmp_path, monkeypatch, worker_kind
):
    engines, factories, context = _inventory_scope(tmp_path, monkeypatch)
    context["idempotency_key"] = "inventory-background:stock-in"

    def execute():
        if worker_kind == "thread":
            with ThreadPoolExecutor(max_workers=1) as pool:
                return pool.submit(_stock_in, context).result(timeout=20)
        ctx = multiprocessing.get_context("spawn")
        results = ctx.Queue()
        if worker_kind.startswith("dispatcher"):
            run = AgentRun(user_id="1", message="approved inbound", status="waiting_user")
            inbound = {**_inbound_request(), "risk": "high", "idempotent": False}
            step = AgentStep(status="waiting_user", **inbound)
            run.steps = [step]
            run.metadata["plan"] = plan_to_dict(
                PlanGraph(
                    plan_id=run.run_id,
                    intent="approved inventory inbound",
                    nodes=[WorkflowNode(**inbound)],
                    metadata={"approval_required_node_ids": [step.node_id]},
                )
            )
            run.metadata["runtime_context"] = dict(context)
            apply_approved_step(run, step, approved_by="1")
            SQLAlchemyAgentRunRepository().save(run)
            queue = SQLAlchemyTaskExecutionRepository()
            queue.enqueue(run)
            if worker_kind == "dispatcher_recovery":
                from app.db.models.agent import AgentTaskExecutionRecord

                departed = ctx.Process(target=_child_claim_and_exit, args=(run.run_id,))
                departed.start()
                departed.join(timeout=15)
                if departed.is_alive():
                    departed.terminate()
                    departed.join(timeout=5)
                    pytest.fail("old claimant did not exit")
                assert departed.exitcode == 0
                assert queue.get(run.run_id).lease_owner == "departed-worker"
                # Expired ownership with no business step started is safe to resume.
                with factories["host"].begin() as db:
                    db.query(AgentTaskExecutionRecord).filter_by(run_id=run.run_id).update(
                        {"lease_expires_at": "2000-01-01T00:00:00+00:00"}
                    )
            child = ctx.Process(target=_child_dispatch, args=(run.run_id, results))
        else:
            child = ctx.Process(target=_child_stock_in, args=(context, results))
        try:
            child.start()
            result = results.get(timeout=25)
            child.join(timeout=10)
            assert child.exitcode == 0
            if worker_kind.startswith("dispatcher"):
                assert result["recovery_count"] == (
                    1 if worker_kind == "dispatcher_recovery" else 0
                )
            return result
        finally:
            if child.is_alive():
                child.terminate()
                child.join(timeout=5)
            results.close()

    try:
        response = execute()
        assert response["success"], response
        with factories["host"].begin() as db:
            db.query(UserSession).filter_by(
                session_id="private-session"
            ).one().entitled_mod_ids_json = "[]"
        denied = execute()
        assert denied["success"] is False
        assert denied["error_code"] == "tool_identity_required"
        for name, factory in factories.items():
            with tenant_scope(1), factory() as db:
                movements = db.query(InventoryTransaction).all()
                ledgers = db.query(InventoryLedger).all()
                assert len(movements) == len(ledgers) == (1 if name == "host" else 0)
                if name == "host":
                    assert movements[0].tenant_id == ledgers[0].tenant_id == 1
                    assert float(movements[0].quantity) == float(ledgers[0].quantity) == 50
    finally:
        for engine in engines.values():
            engine.dispose()


@pytest.fixture(params=["stock_in", "stock_out", "transfer"])
def verified_inventory(tmp_path, monkeypatch, request):
    from app.application.agent_orchestrator import AgentOrchestrator
    from app.application.agent_orchestrator.run_repository import InMemoryAgentRunRepository
    from app.application.inventory_app_service import InventoryAppService

    engines, factories, context = _inventory_scope(tmp_path, monkeypatch)
    orchestrator = AgentOrchestrator(
        repository=InMemoryAgentRunRepository(),
        tool_executor=SimpleNamespace(execute=AgentToolExecutor().execute),
    )

    def approved(action, **params):
        node = WorkflowNode("stock", "inventory", action, params={"product_id": 1, **params})
        run = orchestrator.start_run_from_plan(
            user_id="1",
            message="Original inventory movement",
            runtime_context=context,
            plan=PlanGraph(plan_id="inventory-proof", intent="inventory", nodes=[node]),
        )
        assert run.status == "waiting_user" and not run.tool_calls
        run = orchestrator.continue_run(run.run_id, approved_by="1")
        assert run.status == "completed", run.tool_calls[0].metadata["verification"]
        return run

    try:
        if request.param == "transfer":
            with tenant_scope(1), factories["host"].begin() as db:
                db.add(Warehouse(code="SECOND", name="other warehouse", status="active"))
            approved("stock_in", warehouse_id=1, quantity=6.5, batch_no="A")
            run = approved("transfer", from_warehouse_id=1, to_warehouse_id=2,
                           quantity=2.5, operator="owner", remark="allocated")
        elif request.param == "out_implicit_position":
            with tenant_scope(1), factories["host"].begin() as db:
                db.add(StorageLocation(id=7, warehouse_id=1, code="S7"))
            inbound = approved("stock_in", warehouse_id=1, quantity=4, location_id=7, batch_no="A")
            run = inbound, approved("stock_out", warehouse_id=1, quantity=2)
        else:
            if request.param == "stock_out":
                with tenant_scope(1), factories["host"].begin() as db:
                    db.add(InventoryLedger(product_id=1, warehouse_id=1, quantity=10,
                                           available_quantity=10, reserved_quantity=0))
            run = approved(request.param, warehouse_id=1, quantity=2.5, reference_id=9,
                           reference_type="verification-test", operator="owner",
                           remark="original approved movement",
                           **({"unit_price": 4} if request.param == "stock_in" else {}))
        for action in ("inventory_in", "inventory_out", "inventory_transfer"):
            monkeypatch.setattr(
                InventoryAppService,
                action,
                lambda *_a, **_k: pytest.fail("Readback must never post stock"),
            )
        yield engines, factories, run
    finally:
        for engine in engines.values():
            engine.dispose()


def _proof_context(run):
    step = run.steps[0]
    return {
        **run.metadata["runtime_context"], "run_id": run.run_id,
        "step_id": step.step_id, **task_execution_context(run, step),
    }


def _readback(run, context=None):
    return verify_step_result(
        run=run, step=run.steps[0], call=run.tool_calls[0], context=context or _proof_context(run)
    )


@pytest.mark.parametrize("verified_inventory", ["out_implicit_position"], indirect=True)
def test_outbound_rechecks_automatically_selected_lot_and_posting(verified_inventory):
    _, factories, (inbound, run) = verified_inventory
    data = run.tool_calls[0].output["data"]
    assert (data["batch_no"], data["location_id"]) == ("A", 7)
    assert _readback(inbound)["accepted"] and _readback(run)["accepted"]
    with tenant_scope(1), factories["host"].begin() as db:
        db.get(InventoryTransaction, data["movement_id"]).batch_no = "B"
    assert not _readback(inbound)["accepted"] and not _readback(run)["accepted"]
    with tenant_scope(1), factories["host"].begin() as db:
        posted = db.get(InventoryTransaction, data["movement_id"])
        posted.batch_no = None
        posted.document_posting = False
    assert not _readback(inbound)["accepted"]
    with tenant_scope(1), factories["host"].begin() as db:
        posted = db.get(InventoryTransaction, data["movement_id"])
        posted.document_posting = True
        posted.created_at += timedelta(seconds=1)
    assert not _readback(run)["accepted"]


@pytest.mark.parametrize("verified_inventory", ["transfer"], indirect=True)
def test_transfer_readback_requires_live_transfer_permission(verified_inventory):
    _, factories, run = verified_inventory
    with factories["host"].begin() as db:
        role = db.query(Role).filter_by(name="inventory-owner").one()
        role.permissions = [p for p in role.permissions if p.code != "tool.inventory.transfer"]
        assert "tool.inventory.query_transactions" in {p.code for p in role.permissions}
    report = _readback(run)
    assert not report["accepted"] and report["code"] == "result_read_permission_unavailable", report


@pytest.mark.parametrize("verified_inventory", ["transfer"], indirect=True)
@pytest.mark.parametrize("later", ["manual", "other_step", "duplicate", "changed_remark"])
def test_transfer_replay_and_original_movement_history(verified_inventory, later):
    _, factories, run = verified_inventory
    step, call = run.steps[0], run.tool_calls[0]
    context = _proof_context(run)
    replay = AgentToolExecutor().execute(step, runtime_context=context)
    assert replay["success"] and replay["data"] == call.output["data"]
    with tenant_scope(1), factories["host"]() as db:
        assert db.query(InventoryTransaction).count() == 3
        assert {row.warehouse_id: row.quantity for row in db.query(InventoryLedger)} == {1: 4, 2: 2.5}
    params = dict(step.params)
    if later != "manual":
        params["execution_key"] = context["idempotency_key"] if later != "other_step" else "other"
    if later == "changed_remark":
        params["remark"] = "changed"
    with tenant_scope(1):
        second = InventoryService().inventory_transfer(**params)
        assert second["success"], second
    report = _readback(run, context)
    if later in {"duplicate", "changed_remark"}:
        assert not report["accepted"] and report["code"] == "result_inventory_state_mismatch", report
        return
    assert report["accepted"]
    proof = report["checks"][0]["evidence"]
    for side in ("from", "to"):
        assert proof[f"{side}_movement_id"] == call.output["data"][f"{side}_movement_id"]
    with tenant_scope(1), factories["host"].begin() as db:
        original = db.get(InventoryTransaction, call.output["data"]["from_movement_id"])
        original.remark = db.get(InventoryTransaction, second["data"]["from_movement_id"]).remark
    assert not _readback(run, context)["accepted"]


@pytest.mark.parametrize(
    "change",
    [
        None,
        "receipt",
        "fingerprint",
        "tenant",
        "quantity",
        "available",
        "movement",
        "movement_reference",
        "movement_id",
        "later",
        "broken_history",
        "permission",
        "mod",
    ],
)
def test_inventory_readback_binds_original_receipt_and_live_mod_stock(verified_inventory, change):
    import sqlite3

    from sqlalchemy import event

    from app.application.agent_orchestrator.tool_permission import _idempotency_path

    engines, factories, run = verified_inventory
    step, call = run.steps[0], run.tool_calls[0]
    original = copy.deepcopy(call.output)
    if change in {"receipt", "fingerprint"}:
        with sqlite3.connect(_idempotency_path(create_parent=False)) as db:
            db.execute(
                "DELETE FROM tool_idempotency"
                if change == "receipt"
                else "UPDATE tool_idempotency SET fingerprint = 'different-call'"
            )
    elif change in {"permission", "mod"}:
        with factories["host"].begin() as db:
            if change == "mod":
                db.query(UserSession).one().entitled_mod_ids_json = "[]"
            else:
                role = db.query(Role).filter_by(name="inventory-owner").one()
                role.permissions = [
                    p for p in role.permissions if p.code != "tool.inventory.query_transactions"
                ]
    elif change is not None:
        with tenant_scope(1), factories["host"].begin() as db:
            data = original["data"]
            side = "to" if change in {"available", "tenant", "movement_reference"} else "from"
            ledger = db.get(InventoryLedger, data.get(f"{side}_ledger_id") or data["ledger_id"])
            if change == "tenant":
                ledger.tenant_id = 2
            elif change == "quantity":
                ledger.quantity = 99
            elif change == "available":
                ledger.available_quantity = 0
            elif change in {"movement", "movement_id"}:
                kind = (
                    "transfer_out" if step.action == "transfer" else step.action.removeprefix("stock_")
                )
                movement = db.query(InventoryTransaction).filter_by(
                    ledger_id=ledger.id, transaction_type=kind
                ).one()
                if change == "movement":
                    db.delete(movement)
                else:
                    movement.id += 100
            elif change == "movement_reference":
                db.query(InventoryTransaction).filter_by(ledger_id=ledger.id).one().reference_id = 10
            elif change in {"later", "broken_history"}:
                balance = ledger.quantity
                service = InventoryService()
                params = {
                    "product_id": ledger.product_id,
                    "warehouse_id": ledger.warehouse_id,
                    "batch_no": ledger.batch_no,
                    "quantity": 1,
                    "session": db,
                }
                assert service.inventory_in(**params)["success"]
                if change == "broken_history":
                    assert service.inventory_out(**params)["success"]
                    assert ledger.quantity == balance
                    # Only the link to the previous posting breaks. The final balance still agrees.
                    movements = db.query(InventoryTransaction).filter_by(ledger_id=ledger.id)
                    last = movements.order_by(InventoryTransaction.id.desc()).first()
                    last.before_quantity += 1
                    last.quantity -= 1
    writes = []

    def observe(_connection, _cursor, statement, _params, _context, _many):
        if statement.split()[0].upper() in {"INSERT", "UPDATE", "DELETE"}:
            writes.append(statement)

    for engine in engines.values():
        event.listen(engine, "before_cursor_execute", observe)
    try:
        for _ in range(2):
            report = _readback(run)
            assert report["accepted"] is (change in {None, "later"}), report
            assert report["code"] != "verification_binding_invalid"
            if report["accepted"]:
                proof = report["checks"][0]["evidence"]
                assert proof["scope"] == "current_inventory_state"
                if step.action != "transfer":
                    with tenant_scope(1), factories["host"]() as db:
                        movements = db.query(InventoryTransaction).filter_by(
                            ledger_id=original["data"]["ledger_id"]
                        )
                        first = movements.order_by(InventoryTransaction.id).first()
                        assert original["data"]["movement_id"] == first.id == proof["movement_id"]
        assert writes == [] and call.output == original and len(run.tool_calls) == 1
        for archive in ("archived_a", "archived_b"):
            with tenant_scope(1), factories[archive]() as db:
                assert db.query(InventoryLedger).count() == 0
                assert db.query(InventoryTransaction).count() == 0
    finally:
        for engine in engines.values():
            event.remove(engine, "before_cursor_execute", observe)


def test_inventory_claimed_verified_cannot_borrow_another_call_or_ledger(
    verified_inventory,
):
    from tests.test_application.test_verification_readback import invocation, verify

    _engines, _factories, run = verified_inventory
    actor = SimpleNamespace(user_id=run.user_id, context=run.metadata["runtime_context"])
    case = invocation(
        actor,
        tool="inventory",
        action=run.steps[0].action,
        params=copy.deepcopy(run.steps[0].params),
    )
    assert (
        verify(case, {**copy.deepcopy(run.tool_calls[0].output), "verified": True})["code"]
        == "result_receipt_unavailable"
    )
    case.run.run_id = case.context["run_id"] = run.run_id
    case.context["idempotency_key"] = case.call.metadata["idempotency_key"] = (
        run.tool_calls[0].metadata["idempotency_key"]
    )
    assert verify(case, run.tool_calls[0].output)["code"] == "result_scope_mismatch"
    case.run, case.step, case.call = run, run.steps[0], run.tool_calls[0]

    case.context = _proof_context(run)
    identity = "from_movement_id" if case.step.action == "transfer" else "ledger_id"
    for override in (
        {"verified": True},
        {"data": {**case.call.output["data"], identity: 999}},
    ):
        assert (
            verify(case, {**copy.deepcopy(case.call.output), **override})["code"]
            == "result_receipt_mismatch"
        )
