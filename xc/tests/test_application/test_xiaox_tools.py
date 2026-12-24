from __future__ import annotations

import copy
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.application.agent_orchestrator.orchestrator import AgentOrchestrator
from app.application.agent_orchestrator.run_models import AgentRun, ToolCall
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.domain.task_lifecycle.agent_runtime_contract import build_goal_contract
from app.infrastructure.xiaox import receipts
from app.infrastructure.xiaox.binding import XiaoxBindingError, XiaoxBindingStore
from app.infrastructure.xiaox.receipts import resume_error
from app.infrastructure.xiaox.tools import XiaoxToolBridge
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.result_verification import _adapter
from tests.test_application.test_xiaox_binding import binding_error


def _reopen_sql_store(setup):
    return XiaoxBindingStore(SQLAlchemyAgentRunRepository(session_factory=setup.actor.factory))


def _describe_action(bridge, token, arguments):
    spec = {key: arguments[key] for key in ("tool_id", "action")}
    return bridge.invoke(token, "capability_describe", spec)


def _invoke(bridge, token, name, arguments):
    if name == "execute_action":
        description = _describe_action(bridge, token, arguments)
        arguments = {"schema_digest": description["capability"]["schema_digest"], **arguments}
    return bridge.invoke(token, name, arguments)


def official_customers_output(actor, keyword):
    from app.application import get_customer_app_service
    from app.infrastructure.tenant_scope import tenant_scope
    from app.utils.json_safe import json_safe

    with tenant_scope(actor.tenant_id):
        raw = get_customer_app_service().get_all(keyword=keyword, page=1, per_page=20)
    success, data = bool(raw.get("success")), raw.get("data", [])
    official = json_safe({"success": success, "data": data, "total": raw.get("total"), "raw": raw})
    if official["success"] is not True or not official["data"]:
        raise AssertionError(f"official customers readback missing for {keyword!r}: {official}")
    return official


def bind_official_customers(actor, monkeypatch, names):
    from app.db.models.purchase_unit import PurchaseUnit

    monkeypatch.setattr("app.application.customer_app_service.get_customers_session", actor.factory)
    PurchaseUnit.__table__.create(actor.factory.kw["bind"], checkfirst=True)
    with actor.factory.begin() as db:
        for name in names:
            db.add(PurchaseUnit(unit_name=name, tenant_id=actor.tenant_id, is_active=True))


def _action_args(tool_id, action, params, **extra):
    return {**extra, "tool_id": tool_id, "action": action, "params": params}


def _execute(setup, args, **changes):
    return _invoke(setup.bridge, setup.grant.mcp_token, "execute_action", {**args, **changes})


def _create_args(**extra):
    return _action_args("customers", "create", {"unit_name": "fixture"}, **extra)


def _original_customer_request(setup):
    return _execute(setup, _create_args(call_id="original"))


def _assert_pending_approval(receipt):
    assert receipt["status"] == "waiting_user"
    assert receipt["pending_approval"] is True
    assert receipt["verified"] is False


def _assert_published_create_replays(setup, bridge, args):
    # Use the already published contract, without an intervening describe call.
    first = bridge.invoke(setup.grant.mcp_token, "execute_action", args)
    _assert_pending_approval(first)
    assert first["call_id"].startswith("action_")
    again = bridge.invoke(setup.grant.mcp_token, "execute_action", args)
    assert again["call_id"] == first["call_id"] and again["run_id"] == first["run_id"]
    assert len(setup.store.get(setup.run.run_id).metadata["calls"]) == 1


def _bind_goal(run, *, kind="write", requirements=None):
    from tests.fixtures.xiaox_goal_review import freeze_inventory, official_inventory_requirements

    run.metadata["runtime_type"] = "xiaox"
    contract = build_goal_contract(run)
    run.metadata.update(runtime_goal_contract=contract, runtime_goal_digest=contract["digest"])
    if requirements is None:
        requirements = official_inventory_requirements(run, kind=kind)
    freeze_inventory(run, requirements)


def _make_bridge(
    trusted_actor,
    monkeypatch,
    tmp_path,
    *,
    kind,
    customer_names,
    message="执行企业任务",
    requirements=None,
    history=None,
    extra_permissions=(),
):
    from app.application.agent_orchestrator.tool_executor import AgentToolExecutor

    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    actor = trusted_actor(
        permissions=["customer.edit", "customer.view", "business_db.read", *extra_permissions]
    )
    bind_official_customers(actor, monkeypatch, customer_names)
    repository = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
    run = AgentRun(user_id=str(actor.user_id), message=message, status="running")
    run.metadata["runtime_context"] = actor.context
    if history:
        run.metadata["_xiaox_history"] = history
    _bind_goal(run, kind=kind, requirements=requirements)
    repository.save(run)
    store = XiaoxBindingStore(repository)
    grant = store.create(run.run_id)
    orchestrator = AgentOrchestrator(
        repository=repository, tool_executor=SimpleNamespace(execute=AgentToolExecutor().execute)
    )
    monkeypatch.setenv("MODEL_USAGE_LEDGER_PATH", str(tmp_path / "usage.json"))
    monkeypatch.setenv("MODEL_USAGE_WALLET_BACKEND", "audit")
    return SimpleNamespace(
        actor=actor, store=store, run=run, grant=grant, bridge=XiaoxToolBridge(store, orchestrator)
    )


@pytest.fixture
def bridge_setup(trusted_actor, monkeypatch, tmp_path, request):
    hierarchy = ("lookup", "refine", "finish", "later")
    return _make_bridge(
        trusted_actor,
        monkeypatch,
        tmp_path,
        kind=getattr(request, "param", "read"),
        customer_names=(*hierarchy, "overlap", "direct", "new-parent-evidence"),
    )


@pytest.mark.parametrize("action", ["context", "list"])
def test_employee_read_child_budget(trusted_actor, monkeypatch, tmp_path, action):
    from app.application.agent_runtime.verification_budget import (
        INTERACTIVE_BUDGET_KEY,
        initialize_verification_budget,
        interactive_query_budget,
    )

    setup = _make_bridge(
        trusted_actor, monkeypatch, tmp_path, kind="read", customer_names=(),
        extra_permissions=("employee.execute", "employee.list"),
    )

    def set_budget(parent, _metadata):
        budget = interactive_query_budget(32000)
        parent.metadata[INTERACTIVE_BUDGET_KEY] = budget
        parent.metadata["ai_cost_budget_units"] = budget["cost_units"] + parent.metadata.get(
            "ai_cost_units_total", 0
        )

    setup.store.update(setup.run.run_id, set_budget)
    dispatched = []
    monkeypatch.setattr(setup.bridge.orchestrator, "execute_dispatched_run", dispatched.append)
    params = {"employee_id": "quote-agent", "task": "汇总客户信息"} if action == "context" else {}
    _execute(setup, _action_args("employee", action, params, call_id="read"))
    call = setup.store.get(setup.run.run_id).metadata["calls"]["read"]
    assert call["read_only"] and dispatched == [call["child_run_id"]]
    child = setup.store.repository.get(call["child_run_id"])
    assert child.metadata["ai_cost_budget_units"] == call["reservation_units"]
    if action == "context":
        initialize_verification_budget(
            child, {}, context_window=32000, max_model_calls=24, total_seconds=120
        )
        # The interactive parent keeps two model calls to read the receipt and reply.
        assert not call.get("parallel_read") and call["budget_units"] == 128
    else:
        assert call["parallel_read"] and call["budget_units"] == 1


def test_authority_arguments_and_unbound_tools_never_publish_tasks(bridge_setup):
    setup = bridge_setup
    for params in (
        {"tenant_id": 999},
        {"approved": True},
        {"_actor_authorization": {}},
        {"idempotency_key": "replace"},
    ):
        with binding_error("identity_override"):
            _execute(setup, _action_args("customers", "query", params, call_id="attack"))
    with pytest.raises(XiaoxBindingError):
        args = _action_args("aiopen", "chat", {"message": "re-enter"}, call_id="recursive")
        _execute(setup, args)
    assert setup.store.get(setup.run.run_id).metadata["calls"] == {}
    assert len(setup.store.repository.list_recent()) == 1


@pytest.mark.parametrize("status", ["timed_out", "succeeded", "unknown"])
def test_inactive_run_cannot_dispatch_with_a_live_grant(bridge_setup, monkeypatch, status):
    setup = bridge_setup
    args = _action_args("customers", "query", {}, call_id="late-call")
    description = _describe_action(setup.bridge, setup.grant.mcp_token, args)
    run = setup.store.repository.get(setup.run.run_id)
    run.status = status
    setup.store.repository.save(run)
    before = setup.store.repository.get(run.run_id).to_dict()
    assert not before["metadata"]["xiaox_runtime"].get("revoked")
    dispatched = []
    monkeypatch.setattr(setup.bridge.orchestrator, "execute_dispatched_run", dispatched.append)

    with binding_error("run_inactive"):
        args["schema_digest"] = description["capability"]["schema_digest"]
        setup.bridge.invoke(setup.grant.mcp_token, "execute_action", args)
    assert dispatched == []
    assert len(setup.store.repository.list_recent()) == 1
    assert setup.store.repository.get(run.run_id).to_dict() == before


def _failing_dispatch(setup, monkeypatch, failure):
    dispatch = Mock(side_effect=failure)
    monkeypatch.setattr(setup.bridge.orchestrator, "execute_dispatched_run", dispatch)
    return _action_args("customers", "query", {}, call_id="first")


def _evidence(setup, call_id):
    return setup.bridge.invoke(setup.grant.mcp_token, "task_evidence", {"call_id": call_id})


def test_dispatch_exception_settles_child_and_releases_next_call(bridge_setup, monkeypatch):
    setup = bridge_setup
    args = _failing_dispatch(setup, monkeypatch, AssertionError("vendored source mismatch"))
    with pytest.raises(AssertionError, match="vendored source mismatch"):
        _execute(setup, args)
    first = _evidence(setup, "first")
    assert first["status"] == "failed"
    assert setup.store.repository.get(first["run_id"]).status == "failed"
    assert setup.store.get(setup.run.run_id).metadata.get("reserved_cost_units", 0) == 0

    with pytest.raises(AssertionError, match="vendored source mismatch"):
        _execute(setup, args, call_id="second")
    next_call = _evidence(setup, "second")
    assert next_call["status"] == "failed"
    assert next_call["run_id"] != first["run_id"]


@pytest.mark.parametrize(
    "failure", [ConnectionResetError("MCP connection lost"), TimeoutError("timeout")]
)
def test_operational_dispatch_failure_returns_original_receipt(bridge_setup, monkeypatch, failure):
    setup = bridge_setup
    args = _failing_dispatch(setup, monkeypatch, failure)
    result = _execute(setup, args)
    original = _evidence(setup, "first")
    assert result["status"] == original["status"] == "failed"
    assert result["run_id"] == original["run_id"]
    assert result["verified"] is False
    assert setup.store.get(setup.run.run_id).metadata.get("reserved_cost_units", 0) == 0


def test_write_uses_original_approval_and_stable_task_for_repeated_model_calls(bridge_setup):
    setup = bridge_setup
    args = _create_args(call_id="first")
    first = _execute(setup, args)
    _assert_pending_approval(first)
    assert first["tool_calls"] == []
    assert first["feedback"]["disposition"] == "await_approval"
    assert first["feedback"]["allowed_actions"] == ["task_evidence"]
    assert first["feedback"]["replay_original_call"] is False
    again = _execute(setup, args, call_id="fresh-model-id")
    assert again["task_id"] == first["task_id"]
    assert again["run_id"] == first["run_id"]
    assert len(setup.store.repository.list_recent()) == 2
    child = setup.store.repository.get(first["run_id"])
    assert child.metadata["runtime_context"]["parent_run_id"] == setup.run.run_id
    assert child.metadata["plan"]["nodes"][0]["params"] == args["params"]
    card = first["approval_card"]
    assert card["kind"] == "approval_pending"
    assert card["run_id"] == child.run_id and card["plan_id"] == child.plan_id
    assert card["blocking_nodes"] == [child.steps[0].node_id]
    assert card["approval_nodes"][0]["step_id"] == child.steps[0].step_id
    assert card["approval_nodes"][0]["params"] == args["params"]
    assert "approval_grant" not in card


def test_employee_execute_describe_then_execute_dispatches_real_child(
    trusted_actor, monkeypatch, tmp_path
):
    setup = _make_bridge(
        trusted_actor,
        monkeypatch,
        tmp_path,
        kind="write",
        customer_names=(),
        extra_permissions=("employee.execute",),
    )
    dispatched = []
    monkeypatch.setattr(setup.bridge.orchestrator, "execute_dispatched_run", dispatched.append)
    raw_args = _action_args(
        "employee",
        "execute",
        {"employee_id": "xc-smart-accountant", "task": "小规模纳税人增值税征收率一般是多少？"},
        call_id="emp-call-1",
    )
    missing = setup.bridge.invoke(setup.grant.mcp_token, "execute_action", dict(raw_args))
    assert missing["error_code"] == "contract_not_published"
    assert "capability_describe" in missing["message"], missing
    assert "未安装" in missing["message"], missing
    assert setup.store.get(setup.run.run_id).metadata["calls"] == {}

    described = setup.bridge.invoke(
        setup.grant.mcp_token, "capability_describe", {"tool_id": "employee", "action": "execute"}
    )
    assert described["success"] is True
    receipt = setup.bridge.invoke(setup.grant.mcp_token, "execute_action", dict(raw_args))
    assert receipt.get("error_code") != "contract_not_published", receipt
    calls = setup.store.get(setup.run.run_id).metadata["calls"]
    assert calls, receipt
    call = next(iter(calls.values()))
    child = setup.store.repository.get(call["child_run_id"])
    assert child is not None


def test_host_owned_generic_write_contract_preserves_approval_and_deduplication(bridge_setup):
    setup = bridge_setup
    args = _create_args()
    missing = setup.bridge.invoke(setup.grant.mcp_token, "execute_action", args)
    assert missing["status"] == "not_started"
    assert missing["error_code"] == "contract_not_published"
    assert setup.store.get(setup.run.run_id).metadata["calls"] == {}
    found = setup.bridge.invoke(
        setup.grant.mcp_token, "capability_search", {"query": "customers.create"}
    )
    assert any(
        row["tool_id"] == "customers" and row["action"] == "create" for row in found["capabilities"]
    )
    _assert_published_create_replays(setup, setup.bridge, args)
    assert len(setup.store.repository.list_recent()) == 2
    assert "call_id" not in args and "schema_digest" not in args


def _reopen_customer_create(setup, invalidate=None):
    args = _create_args()
    _describe_action(setup.bridge, setup.grant.mcp_token, args)
    if invalidate is not None:
        setup.store.update(setup.run.run_id, invalidate)
    store = XiaoxBindingStore(setup.store.repository)
    return XiaoxToolBridge(store, setup.bridge.orchestrator), args


def test_published_contract_survives_reopened_bridge_with_original_approval(bridge_setup):
    reopened, args = _reopen_customer_create(bridge_setup)
    _assert_published_create_replays(bridge_setup, reopened, args)


@pytest.mark.parametrize(
    ("invalidated", "error_code"),
    [("generation", "contract_not_published"), ("digest", "schema_changed")],
)
def test_published_contract_snapshot_fails_closed(bridge_setup, invalidated, error_code):
    setup = bridge_setup

    def invalidate(_run, metadata):
        snapshot = metadata["published_contracts"]
        if invalidated == "generation":
            snapshot["generation"] -= 1
        else:
            snapshot["entries"] = dict.fromkeys(snapshot["entries"], "0" * 64)

    reopened, args = _reopen_customer_create(setup, invalidate)
    result = reopened.invoke(setup.grant.mcp_token, "execute_action", args)
    assert result["status"] == "not_started"
    assert result["error_code"] == error_code
    assert setup.store.get(setup.run.run_id).metadata["calls"] == {}
    assert len(setup.store.repository.list_recent()) == 1


def test_changed_write_cannot_reuse_an_approved_request_identity(bridge_setup):
    setup = bridge_setup
    args = _create_args(call_id="original")
    first = _execute(setup, args)
    with binding_error("call_conflict"):
        _execute(setup, args, params={"unit_name": "different-object"})
    assert len(setup.store.repository.list_recent()) == 2
    child = setup.store.repository.get(first["run_id"])
    assert child.steps[0].params == args["params"]


_WORKFLOW_TOOL = "app.application.facades.tools_facade.execute_registered_workflow_tool"


def _new_goal(setup, message, *, kind, **grant_options):
    run = AgentRun(user_id=setup.run.user_id, message=message, status="running")
    run.metadata["runtime_context"] = setup.actor.context
    _bind_goal(run, kind=kind)
    setup.store.repository.save(run)
    return run, setup.store.create(run.run_id, **grant_options)


def _customer_query(bridge, grant, keyword, **extra):
    args = _action_args("customers", "query", {"keyword": keyword}, **extra)
    return _invoke(bridge, grant.mcp_token, "execute_action", args)


def _track_customer_queries(monkeypatch, *, unavailable=None):
    from app.application.facades.tools_facade import execute_registered_workflow_tool

    dispatched = []

    def dispatch(tool, action, params):
        value = params["keyword"] if unavailable is not None else params
        dispatched.append((tool, action, value))
        if unavailable is not None and value == unavailable:
            return {
                "success": False,
                "message": "查询资源暂时不可用",
                "retryable": True,
                "execution": {"outcome": "not_executed", "committed": False, "effect": "none"},
            }
        return execute_registered_workflow_tool(tool, action, params)

    monkeypatch.setattr(_WORKFLOW_TOOL, dispatch)
    return dispatched


def test_duplicate_read_reuses_completed_receipt_instead_of_rerunning(bridge_setup, monkeypatch):
    _, grant = _new_goal(bridge_setup, "查询客户", kind="read")
    dispatched = _track_customer_queries(monkeypatch)
    first = _customer_query(bridge_setup.bridge, grant, "first")
    assert first["verified"] is True
    second = _customer_query(bridge_setup.bridge, grant, "first", call_id="fresh-model-id")
    assert second["duplicate_suppressed"] is True
    assert second["call_id"] == first["call_id"]
    assert len(dispatched) == 1


def test_dynamic_observations_use_reopened_sql_child_evidence(bridge_setup, monkeypatch):
    setup = bridge_setup
    run, grant = _new_goal(setup, "查询产品并按结果继续查询", kind="write")
    dispatched = _track_customer_queries(monkeypatch, unavailable="unavailable")
    first = _customer_query(setup.bridge, grant, "first", call_id="first")
    assert first["verified"] is True, first.get("verification")
    assert first["feedback"]["disposition"] == "continue_remaining_plan"
    assert first["feedback"]["allowed_actions"] == ["capability_search", "execute_action"]
    failed = _customer_query(setup.bridge, grant, "unavailable", call_id="remaining")
    assert failed["status"] == "failed" and failed["verified"] is False
    feedback = failed["feedback"]
    assert feedback["parent_run_id"] == run.run_id
    assert feedback["call_id"] == "remaining"
    assert feedback["disposition"] == "replan_remaining"
    assert feedback["result_state"] == "failed"
    assert feedback["reason"]
    assert feedback["preserve_completed_steps"] is True
    assert feedback["authority_recheck_required"] is True
    assert feedback["allowed_actions"] == [
        "task_evidence",
        "capability_search",
        "execute_action",
    ]
    # Advice never grants access to another employee/account capability.
    with pytest.raises(XiaoxBindingError):
        setup.bridge.authorized_action_spec(
            setup.store.get(run.run_id),
            {"tool_id": "finance", "action": "ledger_query", "params": {}},
        )
    assert failed["execution"] == {
        "outcome": "not_executed",
        "committed": False,
        "effect": "none",
    }
    frozen = {
        receipt["run_id"]: copy.deepcopy(setup.store.repository.get(receipt["run_id"]).to_dict())
        for receipt in (first, failed)
    }
    setup.store.close(run.run_id, "waiting_user")
    reopened = _reopen_sql_store(setup)
    renewed = reopened.create(run.run_id)
    bridge = XiaoxToolBridge(reopened, setup.bridge.orchestrator)

    assert resume_error(reopened, renewed.binding, reopened.receipt_snapshot(run.run_id)) == ""
    # Replanning uses new work on the original parent; it cannot mutate any
    # submitted action or replay a completed prefix after SQL reconnect.
    with binding_error("call_conflict"):
        _customer_query(bridge, renewed, "changed", call_id="first")
    replay = _customer_query(bridge, renewed, "first", call_id="first")
    assert replay["run_id"] == first["run_id"] and replay["verified"] is True
    second = _customer_query(bridge, renewed, "second", call_id="second")
    assert second["verified"] is True and second["run_id"] != first["run_id"]
    snapshot = reopened.receipt_snapshot(run.run_id)
    assert len(snapshot) == 3
    assert {row["call_id"]: row["receipt"]["verified"] for row in snapshot} == {
        "first": True,
        "remaining": False,
        "second": True,
    }
    for child_id, original in frozen.items():
        assert reopened.repository.get(child_id).to_dict() == original
    assert dispatched == [
        ("customers", "query", "first"),
        ("customers", "query", "unavailable"),
        ("customers", "query", "second"),
    ]


def _report(check_id, source, code, *, ready=True, **evidence):
    state = "passed" if ready else "unavailable"
    check = {"check_id": check_id, "status": state, "source": source, "evidence": evidence}
    return {"status": "verified" if ready else "inconclusive", "code": code, "checks": [check]}


def test_acknowledged_child_completion_uses_original_independent_readback(
    bridge_setup, monkeypatch, tmp_path
):
    import sqlite3

    from app.application.agent_orchestrator.verification_recovery import (
        reverify_run,
        verification_can_finalize,
    )

    setup = bridge_setup
    source = tmp_path / "acknowledged-result.sqlite"
    with sqlite3.connect(source) as db:
        db.execute("CREATE TABLE result (request_id TEXT PRIMARY KEY, completed INTEGER)")
        db.execute("INSERT INTO result VALUES ('original-request', 0)")
    pending = {"success": False, "execution_state": "pending", "request_id": "original-request"}
    dispatch = Mock(side_effect=lambda *_: pending.copy())
    dispatched = dispatch.call_args_list

    def readback(**kwargs):
        with sqlite3.connect(source) as db:
            row = db.execute(
                "SELECT completed FROM result WHERE request_id = ?",
                (kwargs["output"]["request_id"],),
            ).fetchone()
        ready = row == (1,)
        return _report(
            "original_request",
            "independent_sqlite_connection",
            "original_result_observed" if ready else "original_result_pending",
            ready=ready,
            request_id="original-request",
            completed=ready,
        )

    monkeypatch.setattr(_WORKFLOW_TOOL, dispatch)
    _adapter(monkeypatch, readback)
    args = _action_args("customers", "query", {}, call_id="original")
    first = _execute(setup, args)
    assert first["status"] == "running" and first["verified"] is False
    with binding_error("call_in_progress"):
        _execute(setup, args, call_id="next")
    original = copy.deepcopy(setup.store.repository.get(first["run_id"]).tool_calls[0].output)
    with sqlite3.connect(source) as db:
        db.execute("UPDATE result SET completed = 1 WHERE request_id = 'original-request'")
    observed = reverify_run(setup.store.repository, first["run_id"])
    assert verification_can_finalize(observed)
    setup.bridge.orchestrator.retry_run(first["run_id"], requested_by=setup.run.user_id)
    completed = setup.bridge.orchestrator.execute_dispatched_run(first["run_id"])
    assert completed.status == "completed"
    receipt = _evidence(setup, "original")
    assert receipt["verified"] is True and receipt["status"] == "completed"
    assert receipt["run_id"] == first["run_id"] and receipt["task_id"] == first["task_id"]
    assert receipt["tool_calls"][0]["output"] == original
    assert len(dispatched) == 1 and len(completed.tool_calls) == 1


@pytest.mark.parametrize(
    ("tool_id", "action", "params"),
    [
        ("customers", "query", {"keyword": "fixture"}),
        ("business_db", "read", {"entity": "customers", "keyword": "fixture"}),
    ],
)
def test_read_executes_controlled_chain_and_replays_persisted_receipt(
    bridge_setup, monkeypatch, tool_id, action, params
):
    setup = bridge_setup
    calls = []

    def dispatch(tool, action, params):
        from app.infrastructure.tenant_scope import current_tenant_id

        assert current_tenant_id() == setup.actor.tenant_id
        assert params["_runtime_context"]["parent_run_id"] == setup.run.run_id
        calls.append((tool, action))
        return {"success": True, "data": [{"model_number": "fixture", "price": 12}]}

    def readback(**_):
        return _report("business_read", "business_db", "result_verified", scope="independent_read")

    monkeypatch.setattr(_WORKFLOW_TOOL, dispatch)
    _adapter(monkeypatch, readback)
    args = _action_args(tool_id, action, params, call_id="read")
    receipt = _execute(setup, args)
    child = setup.store.repository.get(receipt["run_id"])
    assert receipt["verified"] is True, (
        receipt,
        child.error,
        [s.output for s in child.steps],
        calls,
    )
    reopened = XiaoxToolBridge(_reopen_sql_store(setup))
    replay = _invoke(reopened, setup.grant.mcp_token, "execute_action", args)
    assert replay["run_id"] == receipt["run_id"]
    assert replay["verified"] is True
    assert calls == [(tool_id, action)]


def test_lost_claim_without_child_cannot_be_replayed(bridge_setup):
    setup = bridge_setup
    setup.store.claim_call(
        setup.run.run_id,
        "lost",
        **_create_args(),
        read_only=False,
        generation=setup.grant.binding.metadata["generation"],
    )
    active = _evidence(setup, "lost")
    assert active["status"] == "claimed"
    assert active["in_progress"] is True
    setup.store.close(setup.run.run_id, "interrupted")
    result = setup.store.receipt_snapshot(setup.run.run_id)[0]["receipt"]
    assert result["outcome"] == "unknown"
    with binding_error("reconciliation_required"):
        setup.store.create(setup.run.run_id)
    assert len(setup.store.repository.list_recent()) == 1


def _drop_child_ack(_run, metadata):
    metadata["calls"]["original"].update(child_run_id="")


@pytest.mark.parametrize("bound", [False, True])
def test_original_child_receipt_never_follows_a_replacement_attempt(bridge_setup, bound):
    from app.db.models.agent import AgentRunRecord, AgentTaskRecord
    from app.domain.task_lifecycle.subtask_contract import SubtaskContractError

    setup = bridge_setup
    receipt = _original_customer_request(setup)
    original = setup.store.repository.get(receipt["run_id"])
    replacement = copy.deepcopy(original)
    replacement.run_id = AgentRun(user_id=original.user_id, message="replacement").run_id
    replacement.events = []  # A different run cannot reuse the original event identities.
    replacement.metadata["task_context"]["attempt"] = 2
    with pytest.raises(SubtaskContractError):
        setup.store.repository.save(replacement)
    # Model a pre-contract damaged historical ledger directly. The public
    # repository correctly refuses to manufacture this replacement attempt.
    with setup.actor.factory.begin() as db:
        record = db.get(AgentRunRecord, original.run_id)
        fields = ("user_id", "status", "intent", "plan_id", "message", "created_at", "updated_at")
        duplicate = AgentRunRecord(**{field: getattr(record, field) for field in fields})
        duplicate.run_id = replacement.run_id
        duplicate.payload_json = json.dumps(replacement.to_dict(), ensure_ascii=False)
        db.add(duplicate)
        task = db.query(AgentTaskRecord).filter_by(active_run_id=original.run_id).one()
        task.active_run_id = replacement.run_id
        task.attempt = 2
        task.run_count = 2
        db.query(AgentRunRecord).filter_by(run_id=original.run_id).delete()
    if not bound:
        setup.store.update(setup.run.run_id, _drop_child_ack)
    reopened = _reopen_sql_store(setup)
    binding = reopened.get(setup.run.run_id)
    call = binding.metadata["calls"]["original"]
    result = receipts.read_call_receipt(reopened, binding, call)
    assert result["status"] == "unknown"
    assert result["run_id"] == (original.run_id if bound else "")
    assert result["reconciliation_required"] is True and result["retryable"] is False
    assert reopened.repository.get(replacement.run_id).status == "waiting_user"
    assert reopened.get(setup.run.run_id).metadata["calls"]["original"] == call
    snapshot = reopened.receipt_snapshot(setup.run.run_id)[0]
    assert snapshot["receipt"]["status"] == "unknown"
    assert snapshot["child_run_id"] == call["child_run_id"]
    assert reopened.get(setup.run.run_id).run.metadata["non_retryable"] is True
    feedback = receipts.call_feedback(reopened.get(setup.run.run_id), "original")
    assert feedback["disposition"] == "reconcile_original"
    assert feedback["allowed_actions"] == ["task_evidence"]
    assert feedback["replay_original_call"] is False


@pytest.mark.parametrize("field", ["run_id", "task_id"])
@pytest.mark.parametrize("missing", [False, True])
def test_receipt_identity_mismatch_cannot_release_original_reservation(
    bridge_setup, field, missing
):
    setup = bridge_setup
    # Preserve the settled preflight charge while reserving the original ten
    # units for this business call; a foreign receipt must release none of it.
    setup.store.update(
        setup.run.run_id,
        lambda parent, _metadata: parent.metadata.update(
            ai_cost_budget_units=10 + parent.metadata.get("ai_cost_units_total", 0)
        ),
    )
    receipt = _original_customer_request(setup)
    before = setup.store.get(setup.run.run_id)
    assert before.run.metadata["reserved_cost_units"] == 10
    foreign = {**receipt, "status": "completed", "ai_cost_units_total": 4}
    if missing:
        foreign.pop(field)
    else:
        foreign[field] = "another-original-identity"
    with binding_error("evidence_mismatch"):
        setup.store.record_call(
            setup.run.run_id, "original", child_run_id=receipt["run_id"], receipt=foreign
        )
    after = setup.store.get(setup.run.run_id)
    assert after.metadata["calls"] == before.metadata["calls"]
    assert after.run.metadata["reserved_cost_units"] == 10
    assert after.run.metadata["ai_cost_units_total"] == before.run.metadata.get(
        "ai_cost_units_total", 0
    )


@pytest.mark.parametrize(
    ("action", "params", "state"),
    [
        ("query", {"keyword": "direct"}, "completed"),
        ("create", {"unit_name": "fixture"}, "waiting_user"),
    ],
)
def test_late_child_ack_preserves_business_receipt_and_avoids_empty_artifact_sync(
    bridge_setup, monkeypatch, action, params, state
):
    from app.domain.task_lifecycle.agent_runtime_results import receipt_state

    setup = bridge_setup
    observe_sync = Mock(wraps=receipts.sync_child_artifacts)
    monkeypatch.setattr(receipts, "sync_child_artifacts", observe_sync)
    syncs = observe_sync.call_args_list
    args = _action_args("customers", action, params, call_id="original")
    result = _execute(setup, args)
    assert result["status"] == state, result
    assert not result.get("artifacts")
    if action == "create":
        alias = _execute(setup, args, call_id="alias")
        assert alias["run_id"] == result["run_id"]
    before = setup.store.get(setup.run.run_id)
    for _ in range(2):
        setup.store.record_call(setup.run.run_id, "original", child_run_id=result["run_id"])
    after = setup.store.get(setup.run.run_id)
    assert after.metadata["calls"] == before.metadata["calls"]
    assert all(receipt_state(row) == state for row in after.metadata["calls"].values())
    for field in ("reserved_cost_units", "ai_cost_units_total"):
        assert after.run.metadata.get(field) == before.run.metadata.get(field)
    assert syncs == []
    assert result["call_id"] == result["feedback"]["call_id"] == "original"
    for call_id in after.metadata["calls"]:
        observed = _evidence(setup, call_id)
        assert observed["call_id"] == observed["feedback"]["call_id"] == call_id
        assert observed["task_id"] == result["task_id"]
        assert observed["run_id"] == result["run_id"]
        assert observed["status"] == state
    assert syncs == []


def test_lost_child_binding_ack_recovers_only_original_sql_admission(bridge_setup):
    setup = bridge_setup
    original = _original_customer_request(setup)
    setup.store.update(setup.run.run_id, _drop_child_ack)
    reopened = _reopen_sql_store(setup)
    recovered = reopened.receipt_snapshot(setup.run.run_id)[0]
    assert recovered["child_run_id"] == recovered["receipt"]["run_id"] == original["run_id"]
    _assert_pending_approval(recovered["receipt"])
    assert len(reopened.repository.list_recent()) == 2
    assert reopened.repository.get(original["run_id"]).tool_calls == []


@pytest.mark.parametrize("consumer", ["receipt", "browser", "artifact"])
def test_evidence_consumers_reject_an_unsupported_parent_binding(
    bridge_setup, monkeypatch, consumer
):
    setup = bridge_setup
    original = _original_customer_request(setup)
    child = setup.store.repository.get(original["run_id"])
    context = {**child.metadata["runtime_context"], "run_id": child.run_id}
    monkeypatch.setattr(
        "app.application.agent_orchestrator.run_repository.get_agent_run_repository",
        lambda: setup.store.repository,
    )
    setup.store.update(setup.run.run_id, lambda _run, metadata: metadata.update(version=2))
    binding = setup.store.get(setup.run.run_id)
    with binding_error("runtime_contract_unsupported"):
        if consumer == "receipt":
            receipts.read_call_receipt(setup.store, binding, binding.metadata["calls"]["original"])
        elif consumer == "browser":
            receipts.browser_action_receipts(context, "customers")
        else:
            path = f"/api/agent/runs/{child.run_id}/artifacts/original"
            receipts.read_action_artifact(path, context)
    assert setup.store.repository.get(child.run_id).tool_calls == []
