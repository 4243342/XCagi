from __future__ import annotations

import copy
import json
from types import SimpleNamespace

import pytest

from app.application.agent_orchestrator.orchestrator import AgentOrchestrator
from app.application.agent_orchestrator.run_models import AgentRun, ToolCall
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.domain.task_lifecycle.agent_runtime_contract import build_goal_contract
from app.infrastructure.xiaox.binding import XiaoxBindingError, XiaoxBindingStore
from app.infrastructure.xiaox.tools import XiaoxToolBridge
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor


def _invoke(bridge, token, name, arguments):
    if name == "execute_action":
        description = bridge.invoke(
            token,
            "capability_describe",
            {
                "tool_id": arguments["tool_id"],
                "action": arguments["action"],
            },
        )
        arguments = {"schema_digest": description["capability"]["schema_digest"], **arguments}
    return bridge.invoke(token, name, arguments)


def official_customers_output(actor, keyword):
    from app.application import get_customer_app_service
    from app.infrastructure.tenant_scope import tenant_scope
    from app.utils.json_safe import json_safe

    with tenant_scope(actor.tenant_id):
        raw = get_customer_app_service().get_all(keyword=keyword, page=1, per_page=20)
    official = json_safe(
        {
            "success": bool(raw.get("success")),
            "data": raw.get("data", []),
            "total": raw.get("total"),
            "raw": raw,
        }
    )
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


def _bind_goal(run, *, kind="write", requirements=None):
    from tests.fixtures.xiaox_goal_review import freeze_inventory, official_inventory_requirements

    run.metadata["runtime_type"] = "xiaox"
    contract = build_goal_contract(run)
    run.metadata.update(runtime_goal_contract=contract, runtime_goal_digest=contract["digest"])
    freeze_inventory(
        run,
        requirements
        if requirements is not None
        else official_inventory_requirements(run, kind=kind),
    )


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
):
    from app.application.agent_orchestrator.tool_executor import AgentToolExecutor

    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    actor = trusted_actor(permissions=["customer.edit", "customer.view", "business_db.read"])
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
    return _make_bridge(
        trusted_actor,
        monkeypatch,
        tmp_path,
        kind=getattr(request, "param", "read"),
        customer_names=(
            "lookup",
            "refine",
            "finish",
            "later",
            "overlap",
            "direct",
            "new-parent-evidence",
        ),
    )


def test_authority_arguments_and_unbound_tools_never_publish_tasks(bridge_setup):
    setup = bridge_setup
    for params in (
        {"tenant_id": 999},
        {"approved": True},
        {"_actor_authorization": {}},
        {"idempotency_key": "replace"},
    ):
        with pytest.raises(XiaoxBindingError) as error:
            _invoke(
                setup.bridge,
                setup.grant.mcp_token,
                "execute_action",
                {
                    "call_id": "attack",
                    "tool_id": "customers",
                    "action": "query",
                    "params": params,
                },
            )
        assert error.value.code == "identity_override"
    with pytest.raises(XiaoxBindingError):
        _invoke(
            setup.bridge,
            setup.grant.mcp_token,
            "execute_action",
            {
                "call_id": "recursive",
                "tool_id": "aiopen",
                "action": "chat",
                "params": {"message": "re-enter"},
            },
        )
    assert setup.store.get(setup.run.run_id).metadata["calls"] == {}
    assert len(setup.store.repository.list_recent()) == 1


@pytest.mark.parametrize("status", ["timed_out", "succeeded", "unknown"])
def test_inactive_run_cannot_dispatch_with_a_live_grant(bridge_setup, monkeypatch, status):
    setup = bridge_setup
    description = setup.bridge.invoke(
        setup.grant.mcp_token, "capability_describe", {"tool_id": "customers", "action": "query"}
    )
    run = setup.store.repository.get(setup.run.run_id)
    run.status = status
    setup.store.repository.save(run)
    before = setup.store.repository.get(run.run_id).to_dict()
    assert not before["metadata"]["xiaox_runtime"].get("revoked")
    dispatched = []
    monkeypatch.setattr(setup.bridge.orchestrator, "execute_dispatched_run", dispatched.append)

    with pytest.raises(XiaoxBindingError) as error:
        setup.bridge.invoke(
            setup.grant.mcp_token,
            "execute_action",
            {
                "call_id": "late-call",
                "tool_id": "customers",
                "action": "query",
                "params": {},
                "schema_digest": description["capability"]["schema_digest"],
            },
        )
    assert error.value.code == "run_inactive"
    assert dispatched == []
    assert len(setup.store.repository.list_recent()) == 1
    assert setup.store.repository.get(run.run_id).to_dict() == before


def test_dispatch_exception_settles_child_and_releases_next_call(bridge_setup, monkeypatch):
    setup = bridge_setup

    def fail_before_tool(_run_id):
        raise AssertionError("vendored source mismatch")

    monkeypatch.setattr(setup.bridge.orchestrator, "execute_dispatched_run", fail_before_tool)
    args = {"tool_id": "customers", "action": "query", "params": {}, "call_id": "first"}
    with pytest.raises(AssertionError, match="vendored source mismatch"):
        _invoke(setup.bridge, setup.grant.mcp_token, "execute_action", args)
    first = setup.bridge.invoke(setup.grant.mcp_token, "task_evidence", {"call_id": "first"})
    assert first["status"] == "failed"
    assert setup.store.repository.get(first["run_id"]).status == "failed"
    assert setup.store.get(setup.run.run_id).metadata.get("reserved_cost_units", 0) == 0

    with pytest.raises(AssertionError, match="vendored source mismatch"):
        _invoke(
            setup.bridge, setup.grant.mcp_token, "execute_action", {**args, "call_id": "second"}
        )
    next_call = setup.bridge.invoke(setup.grant.mcp_token, "task_evidence", {"call_id": "second"})
    assert next_call["status"] == "failed"
    assert next_call["run_id"] != first["run_id"]


@pytest.mark.parametrize(
    "failure", [ConnectionResetError("MCP connection lost"), TimeoutError("timeout")]
)
def test_operational_dispatch_failure_returns_original_receipt(bridge_setup, monkeypatch, failure):
    setup = bridge_setup

    def fail_before_tool(_run_id):
        raise failure

    monkeypatch.setattr(setup.bridge.orchestrator, "execute_dispatched_run", fail_before_tool)
    args = {"tool_id": "customers", "action": "query", "params": {}, "call_id": "first"}
    result = _invoke(setup.bridge, setup.grant.mcp_token, "execute_action", args)
    original = setup.bridge.invoke(setup.grant.mcp_token, "task_evidence", {"call_id": "first"})
    assert result["status"] == original["status"] == "failed"
    assert result["run_id"] == original["run_id"]
    assert result["verified"] is False
    assert setup.store.get(setup.run.run_id).metadata.get("reserved_cost_units", 0) == 0


def test_write_uses_original_approval_and_stable_task_for_repeated_model_calls(bridge_setup):
    setup = bridge_setup
    args = {
        "call_id": "first",
        "tool_id": "customers",
        "action": "create",
        "params": {"unit_name": "fixture"},
    }
    first = _invoke(setup.bridge, setup.grant.mcp_token, "execute_action", args)
    assert first["status"] == "waiting_user"
    assert first["pending_approval"] is True
    assert first["verified"] is False
    assert first["tool_calls"] == []
    assert first["feedback"]["disposition"] == "await_approval"
    assert first["feedback"]["allowed_actions"] == ["task_evidence"]
    assert first["feedback"]["replay_original_call"] is False
    again = _invoke(
        setup.bridge, setup.grant.mcp_token, "execute_action", {**args, "call_id": "fresh-model-id"}
    )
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


def test_host_owned_generic_write_contract_preserves_approval_and_deduplication(bridge_setup):
    setup = bridge_setup
    args = {"tool_id": "customers", "action": "create", "params": {"unit_name": "fixture"}}
    missing = setup.bridge.invoke(setup.grant.mcp_token, "execute_action", args)
    assert missing["status"] == "not_started"
    assert missing["error_code"] == "contract_not_published"
    assert setup.store.get(setup.run.run_id).metadata["calls"] == {}
    found = setup.bridge.invoke(
        setup.grant.mcp_token, "capability_search", {"query": "customers.create"}
    )
    assert any(row["tool_id"] == "customers" and row["action"] == "create" for row in found["capabilities"])
    first = setup.bridge.invoke(setup.grant.mcp_token, "execute_action", args)
    assert first["pending_approval"] is True and first["verified"] is False
    assert first["call_id"].startswith("action_")
    again = setup.bridge.invoke(setup.grant.mcp_token, "execute_action", args)
    assert again["call_id"] == first["call_id"] and again["run_id"] == first["run_id"]
    assert len(setup.store.get(setup.run.run_id).metadata["calls"]) == 1
    assert len(setup.store.repository.list_recent()) == 2
    assert "call_id" not in args and "schema_digest" not in args


def test_published_contract_survives_reopened_bridge_with_original_approval(bridge_setup):
    setup = bridge_setup
    args = {"tool_id": "customers", "action": "create", "params": {"unit_name": "fixture"}}
    setup.bridge.invoke(
        setup.grant.mcp_token, "capability_describe", {"tool_id": "customers", "action": "create"}
    )
    reopened = XiaoxToolBridge(
        XiaoxBindingStore(setup.store.repository), setup.bridge.orchestrator
    )
    first = reopened.invoke(setup.grant.mcp_token, "execute_action", args)
    assert first["status"] == "waiting_user"
    assert first["pending_approval"] is True and first["verified"] is False
    second = reopened.invoke(setup.grant.mcp_token, "execute_action", args)
    assert second["run_id"] == first["run_id"]
    assert second["call_id"] == first["call_id"]
    assert len(setup.store.get(setup.run.run_id).metadata["calls"]) == 1


@pytest.mark.parametrize(
    ("invalidated", "error_code"),
    [("generation", "contract_not_published"), ("digest", "schema_changed")],
)
def test_published_contract_snapshot_fails_closed(bridge_setup, invalidated, error_code):
    setup = bridge_setup
    args = {"tool_id": "customers", "action": "create", "params": {"unit_name": "fixture"}}
    setup.bridge.invoke(
        setup.grant.mcp_token, "capability_describe", {"tool_id": "customers", "action": "create"}
    )

    def invalidate(_run, metadata):
        snapshot = metadata["published_contracts"]
        if invalidated == "generation":
            snapshot["generation"] -= 1
        else:
            snapshot["entries"] = dict.fromkeys(snapshot["entries"], "0" * 64)

    setup.store.update(setup.run.run_id, invalidate)
    reopened = XiaoxToolBridge(
        XiaoxBindingStore(setup.store.repository), setup.bridge.orchestrator
    )
    result = reopened.invoke(setup.grant.mcp_token, "execute_action", args)
    assert result["status"] == "not_started"
    assert result["error_code"] == error_code
    assert setup.store.get(setup.run.run_id).metadata["calls"] == {}
    assert len(setup.store.repository.list_recent()) == 1


def test_changed_write_cannot_reuse_an_approved_request_identity(bridge_setup):
    setup = bridge_setup
    args = {
        "call_id": "original",
        "tool_id": "customers",
        "action": "create",
        "params": {"unit_name": "fixture"},
    }
    first = _invoke(setup.bridge, setup.grant.mcp_token, "execute_action", args)
    with pytest.raises(XiaoxBindingError) as error:
        _invoke(
            setup.bridge,
            setup.grant.mcp_token,
            "execute_action",
            {**args, "params": {"unit_name": "different-object"}},
        )
    assert error.value.code == "call_conflict"
    assert len(setup.store.repository.list_recent()) == 2
    child = setup.store.repository.get(first["run_id"])
    assert child.steps[0].params == args["params"]


def test_duplicate_read_reuses_completed_receipt_instead_of_rerunning(bridge_setup, monkeypatch):
    from app.application.facades.tools_facade import execute_registered_workflow_tool

    setup = bridge_setup
    run = AgentRun(user_id=setup.run.user_id, message="查询客户", status="running")
    run.metadata["runtime_context"] = setup.actor.context
    _bind_goal(run, kind="read")
    setup.store.repository.save(run)
    grant = setup.store.create(run.run_id)
    dispatched = []

    def dispatch(tool, action, params):
        dispatched.append((tool, action, params))
        return execute_registered_workflow_tool(tool, action, params)

    monkeypatch.setattr(
        "app.application.facades.tools_facade.execute_registered_workflow_tool", dispatch
    )
    args = {"tool_id": "customers", "action": "query", "params": {"keyword": "first"}}
    first = _invoke(setup.bridge, grant.mcp_token, "execute_action", args)
    assert first["verified"] is True
    second = _invoke(
        setup.bridge, grant.mcp_token, "execute_action", {**args, "call_id": "fresh-model-id"}
    )
    assert second["duplicate_suppressed"] is True
    assert second["call_id"] == first["call_id"]
    assert len(dispatched) == 1


def test_dynamic_observations_use_reopened_sql_child_evidence(bridge_setup, monkeypatch):
    from app.application.facades.tools_facade import execute_registered_workflow_tool

    setup = bridge_setup
    run = AgentRun(user_id=setup.run.user_id, message="查询产品并按结果继续查询", status="running")
    run.metadata["runtime_context"] = setup.actor.context
    _bind_goal(run)
    setup.store.repository.save(run)
    grant = setup.store.create(run.run_id)
    dispatched = []

    def dispatch(tool, action, params):
        dispatched.append((tool, action, params["keyword"]))
        if params["keyword"] == "unavailable":
            return {
                "success": False,
                "message": "查询资源暂时不可用",
                "retryable": True,
                "execution": {"outcome": "not_executed", "committed": False, "effect": "none"},
            }
        return execute_registered_workflow_tool(tool, action, params)

    monkeypatch.setattr(
        "app.application.facades.tools_facade.execute_registered_workflow_tool", dispatch
    )
    first = _invoke(
        setup.bridge,
        grant.mcp_token,
        "execute_action",
        {
            "tool_id": "customers",
            "action": "query",
            "params": {"keyword": "first"},
            "call_id": "first",
        },
    )
    assert first["verified"] is True, first.get("verification")
    assert first["feedback"]["disposition"] == "continue_remaining_plan"
    assert first["feedback"]["allowed_actions"] == ["capability_search", "execute_action"]
    failed_args = {
        "tool_id": "customers",
        "action": "query",
        "params": {"keyword": "unavailable"},
        "call_id": "remaining",
    }
    failed = _invoke(setup.bridge, grant.mcp_token, "execute_action", failed_args)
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
    reopened = XiaoxBindingStore(SQLAlchemyAgentRunRepository(session_factory=setup.actor.factory))
    renewed = reopened.create(run.run_id)
    bridge = XiaoxToolBridge(reopened, setup.bridge.orchestrator)
    from app.infrastructure.xiaox.receipts import resume_error

    assert resume_error(reopened, renewed.binding, reopened.receipt_snapshot(run.run_id)) == ""
    # Replanning uses new work on the original parent; it cannot mutate any
    # submitted action or replay a completed prefix after SQL reconnect.
    with pytest.raises(XiaoxBindingError) as conflict:
        _invoke(
            bridge,
            renewed.mcp_token,
            "execute_action",
            {**failed_args, "call_id": "first", "params": {"keyword": "changed"}},
        )
    assert conflict.value.code == "call_conflict"
    replay = _invoke(
        bridge,
        renewed.mcp_token,
        "execute_action",
        {**failed_args, "call_id": "first", "params": {"keyword": "first"}},
    )
    assert replay["run_id"] == first["run_id"] and replay["verified"] is True
    second = _invoke(
        bridge,
        renewed.mcp_token,
        "execute_action",
        {
            "tool_id": "customers",
            "action": "query",
            "params": {"keyword": "second"},
            "call_id": "second",
        },
    )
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


def test_acknowledged_child_completion_uses_original_independent_readback(
    bridge_setup, monkeypatch, tmp_path
):
    import copy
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
    dispatched = []

    def dispatch(*args):
        dispatched.append(args)
        return {"success": False, "execution_state": "pending", "request_id": "original-request"}

    def readback(**kwargs):
        with sqlite3.connect(source) as db:
            row = db.execute(
                "SELECT completed FROM result WHERE request_id = ?",
                (kwargs["output"]["request_id"],),
            ).fetchone()
        ready = row == (1,)
        return {
            "status": "verified" if ready else "inconclusive",
            "code": "original_result_observed" if ready else "original_result_pending",
            "checks": [
                {
                    "check_id": "original_request",
                    "status": "passed" if ready else "unavailable",
                    "source": "independent_sqlite_connection",
                    "evidence": {"request_id": "original-request", "completed": ready},
                }
            ],
        }

    monkeypatch.setattr(
        "app.application.facades.tools_facade.execute_registered_workflow_tool", dispatch
    )
    monkeypatch.setattr(
        "app.application.agent_orchestrator.verification_readback.verify_independent_result",
        readback,
    )
    args = {"tool_id": "customers", "action": "query", "params": {}, "call_id": "original"}
    first = _invoke(setup.bridge, setup.grant.mcp_token, "execute_action", args)
    assert first["status"] == "running" and first["verified"] is False
    with pytest.raises(XiaoxBindingError) as error:
        _invoke(setup.bridge, setup.grant.mcp_token, "execute_action", {**args, "call_id": "next"})
    assert error.value.code == "call_in_progress"
    original = copy.deepcopy(setup.store.repository.get(first["run_id"]).tool_calls[0].output)
    with sqlite3.connect(source) as db:
        db.execute("UPDATE result SET completed = 1 WHERE request_id = 'original-request'")
    observed = reverify_run(setup.store.repository, first["run_id"])
    assert verification_can_finalize(observed)
    setup.bridge.orchestrator.retry_run(first["run_id"], requested_by=setup.run.user_id)
    completed = setup.bridge.orchestrator.execute_dispatched_run(first["run_id"])
    assert completed.status == "completed"
    receipt = _invoke(setup.bridge, setup.grant.mcp_token, "task_evidence", {"call_id": "original"})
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

    monkeypatch.setattr(
        "app.application.facades.tools_facade.execute_registered_workflow_tool", dispatch
    )
    monkeypatch.setattr(
        "app.application.agent_orchestrator.verification_readback.verify_independent_result",
        lambda **_kwargs: {
            "status": "verified",
            "code": "result_verified",
            "checks": [
                {
                    "check_id": "business_read",
                    "status": "passed",
                    "source": "business_db",
                    "evidence": {"scope": "independent_read"},
                }
            ],
        },
    )
    args = {
        "call_id": "read",
        "tool_id": tool_id,
        "action": action,
        "params": params,
    }
    receipt = _invoke(setup.bridge, setup.grant.mcp_token, "execute_action", args)
    child = setup.store.repository.get(receipt["run_id"])
    assert receipt["verified"] is True, (
        receipt,
        child.error,
        [s.output for s in child.steps],
        calls,
    )
    reopened = XiaoxToolBridge(
        XiaoxBindingStore(SQLAlchemyAgentRunRepository(session_factory=setup.actor.factory))
    )
    replay = _invoke(reopened, setup.grant.mcp_token, "execute_action", args)
    assert replay["run_id"] == receipt["run_id"]
    assert replay["verified"] is True
    assert calls == [(tool_id, action)]


def test_lost_claim_without_child_cannot_be_replayed(bridge_setup):
    setup = bridge_setup
    setup.store.claim_call(
        setup.run.run_id,
        "lost",
        tool_id="customers",
        action="create",
        params={"unit_name": "fixture"},
        read_only=False,
        generation=setup.grant.binding.metadata["generation"],
    )
    active = _invoke(setup.bridge, setup.grant.mcp_token, "task_evidence", {"call_id": "lost"})
    assert active["status"] == "claimed"
    assert active["in_progress"] is True
    setup.store.close(setup.run.run_id, "interrupted")
    result = setup.store.receipt_snapshot(setup.run.run_id)[0]["receipt"]
    assert result["outcome"] == "unknown"
    with pytest.raises(XiaoxBindingError) as error:
        setup.store.create(setup.run.run_id)
    assert error.value.code == "reconciliation_required"
    assert len(setup.store.repository.list_recent()) == 1


@pytest.mark.parametrize("bound", [False, True])
def test_original_child_receipt_never_follows_a_replacement_attempt(bridge_setup, bound):
    from app.db.models.agent import AgentRunRecord, AgentTaskRecord
    from app.domain.task_lifecycle.subtask_contract import SubtaskContractError
    from app.infrastructure.xiaox.receipts import read_call_receipt

    setup = bridge_setup
    receipt = _invoke(
        setup.bridge,
        setup.grant.mcp_token,
        "execute_action",
        {
            "call_id": "original",
            "tool_id": "customers",
            "action": "create",
            "params": {"unit_name": "fixture"},
        },
    )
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
        db.add(
            AgentRunRecord(
                run_id=replacement.run_id,
                user_id=record.user_id,
                status=record.status,
                intent=record.intent,
                plan_id=record.plan_id,
                message=record.message,
                payload_json=json.dumps(replacement.to_dict(), ensure_ascii=False),
                created_at=record.created_at,
                updated_at=record.updated_at,
            )
        )
        task = db.query(AgentTaskRecord).filter_by(active_run_id=original.run_id).one()
        task.active_run_id = replacement.run_id
        task.attempt = 2
        task.run_count = 2
        db.query(AgentRunRecord).filter_by(run_id=original.run_id).delete()
    if not bound:
        setup.store.update(
            setup.run.run_id,
            lambda _run, metadata: metadata["calls"]["original"].update(child_run_id=""),
        )
    reopened = XiaoxBindingStore(SQLAlchemyAgentRunRepository(session_factory=setup.actor.factory))
    binding = reopened.get(setup.run.run_id)
    call = binding.metadata["calls"]["original"]
    result = read_call_receipt(reopened, binding, call)
    assert result["status"] == "unknown"
    assert result["run_id"] == (original.run_id if bound else "")
    assert result["reconciliation_required"] is True and result["retryable"] is False
    assert reopened.repository.get(replacement.run_id).status == "waiting_user"
    assert reopened.get(setup.run.run_id).metadata["calls"]["original"] == call
    snapshot = reopened.receipt_snapshot(setup.run.run_id)[0]
    assert snapshot["receipt"]["status"] == "unknown"
    assert snapshot["child_run_id"] == call["child_run_id"]
    assert reopened.get(setup.run.run_id).run.metadata["non_retryable"] is True
    from app.infrastructure.xiaox.receipts import call_feedback

    feedback = call_feedback(reopened.get(setup.run.run_id), "original")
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
    receipt = _invoke(
        setup.bridge,
        setup.grant.mcp_token,
        "execute_action",
        {
            "call_id": "original",
            "tool_id": "customers",
            "action": "create",
            "params": {"unit_name": "fixture"},
        },
    )
    before = setup.store.get(setup.run.run_id)
    assert before.run.metadata["reserved_cost_units"] == 10
    foreign = {**receipt, "status": "completed", "ai_cost_units_total": 4}
    if missing:
        foreign.pop(field)
    else:
        foreign[field] = "another-original-identity"
    with pytest.raises(XiaoxBindingError) as error:
        setup.store.record_call(
            setup.run.run_id, "original", child_run_id=receipt["run_id"], receipt=foreign
        )
    assert error.value.code == "evidence_mismatch"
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
    from app.infrastructure.xiaox import receipts

    setup = bridge_setup
    syncs = []
    original_sync = receipts.sync_child_artifacts

    def observe_sync(*args):
        syncs.append(args[1:])
        return original_sync(*args)

    monkeypatch.setattr(receipts, "sync_child_artifacts", observe_sync)
    args = {
        "call_id": "original",
        "tool_id": "customers",
        "action": action,
        "params": params,
    }
    result = _invoke(setup.bridge, setup.grant.mcp_token, "execute_action", args)
    assert result["status"] == state, result
    assert not result.get("artifacts")
    if action == "create":
        alias = _invoke(
            setup.bridge, setup.grant.mcp_token, "execute_action",
            {**args, "call_id": "alias"},
        )
        assert alias["run_id"] == result["run_id"]
    before = setup.store.get(setup.run.run_id)
    for _ in range(2):
        setup.store.record_call(
            setup.run.run_id, "original", child_run_id=result["run_id"]
        )
    after = setup.store.get(setup.run.run_id)
    assert after.metadata["calls"] == before.metadata["calls"]
    assert all(receipt_state(row) == state for row in after.metadata["calls"].values())
    assert after.run.metadata.get("reserved_cost_units") == before.run.metadata.get(
        "reserved_cost_units"
    )
    assert after.run.metadata.get("ai_cost_units_total") == before.run.metadata.get(
        "ai_cost_units_total"
    )
    assert syncs == []
    assert result["call_id"] == result["feedback"]["call_id"] == "original"
    for call_id in after.metadata["calls"]:
        observed = setup.bridge.invoke(
            setup.grant.mcp_token, "task_evidence", {"call_id": call_id}
        )
        assert observed["call_id"] == observed["feedback"]["call_id"] == call_id
        assert observed["task_id"] == result["task_id"]
        assert observed["run_id"] == result["run_id"]
        assert observed["status"] == state
    assert syncs == []


def test_lost_child_binding_ack_recovers_only_original_sql_admission(bridge_setup):
    setup = bridge_setup
    original = _invoke(
        setup.bridge,
        setup.grant.mcp_token,
        "execute_action",
        {
            "call_id": "original",
            "tool_id": "customers",
            "action": "create",
            "params": {"unit_name": "fixture"},
        },
    )
    setup.store.update(
        setup.run.run_id,
        lambda _run, metadata: metadata["calls"]["original"].update(child_run_id=""),
    )
    reopened = XiaoxBindingStore(SQLAlchemyAgentRunRepository(session_factory=setup.actor.factory))
    recovered = reopened.receipt_snapshot(setup.run.run_id)[0]
    assert recovered["child_run_id"] == recovered["receipt"]["run_id"] == original["run_id"]
    assert recovered["receipt"]["status"] == "waiting_user"
    assert recovered["receipt"]["pending_approval"] is True
    assert recovered["receipt"]["verified"] is False
    assert len(reopened.repository.list_recent()) == 2
    assert reopened.repository.get(original["run_id"]).tool_calls == []


@pytest.mark.parametrize("consumer", ["receipt", "browser", "artifact"])
def test_evidence_consumers_reject_an_unsupported_parent_binding(
    bridge_setup, monkeypatch, consumer
):
    from app.infrastructure.xiaox.receipts import (
        browser_action_receipts,
        read_action_artifact,
        read_call_receipt,
    )

    setup = bridge_setup
    original = _invoke(
        setup.bridge,
        setup.grant.mcp_token,
        "execute_action",
        {
            "call_id": "original",
            "tool_id": "customers",
            "action": "create",
            "params": {"unit_name": "fixture"},
        },
    )
    child = setup.store.repository.get(original["run_id"])
    context = {**child.metadata["runtime_context"], "run_id": child.run_id}
    monkeypatch.setattr(
        "app.application.agent_orchestrator.run_repository.get_agent_run_repository",
        lambda: setup.store.repository,
    )
    setup.store.update(setup.run.run_id, lambda _run, metadata: metadata.update(version=2))
    binding = setup.store.get(setup.run.run_id)
    with pytest.raises(XiaoxBindingError) as error:
        if consumer == "receipt":
            read_call_receipt(setup.store, binding, binding.metadata["calls"]["original"])
        elif consumer == "browser":
            browser_action_receipts(context, "customers")
        else:
            read_action_artifact(f"/api/agent/runs/{child.run_id}/artifacts/original", context)
    assert error.value.code == "runtime_contract_unsupported"
    assert setup.store.repository.get(child.run_id).tool_calls == []


@pytest.mark.parametrize("claimed_success", [False, True])
def test_http_403_inside_transport_success_does_not_verify_business_success(
    bridge_setup, claimed_success
):
    setup = bridge_setup
    result = _invoke(
        setup.bridge,
        setup.grant.mcp_token,
        "execute_action",
        {
            "call_id": "write",
            "tool_id": "customers",
            "action": "create",
            "params": {"unit_name": "fixture"},
        },
    )
    child = setup.store.repository.get(result["run_id"])
    for status in ("queued", "running"):
        child.status = status
        setup.store.repository.save(child)
    child.status = "completed"
    step = child.steps[0]
    step.status = "completed"
    step.output = {"success": claimed_success, "status_code": 403, "data": {"message": "denied"}}
    child.tool_calls.append(
        ToolCall(
            step_id=step.step_id,
            node_id=step.node_id,
            tool_id=step.tool_id,
            action=step.action,
            params=step.params,
            status="completed",
            output=step.output,
        )
    )
    setup.store.repository.save(child)
    result = _invoke(setup.bridge, setup.grant.mcp_token, "task_evidence", {"call_id": "write"})
    assert result["verified"] is False
    # A definite denied receipt remains a recoverable failure. A contradictory
    # completed-write claim lacks proof of no effect and must never replay.
    assert result["status"] == ("unknown" if claimed_success else "failed")
    assert result["reconciliation_required"] is claimed_success


def test_draft_instructions_require_direct_delivery_without_internal_ids():
    from app.application.agent_runtime.chat import _INSTRUCTIONS
    from app.infrastructure.xiaox.tools import mcp_tool_definitions

    request_input = next(tool for tool in mcp_tool_definitions() if tool.name == "request_input")
    # B1：行程、预算拆分等草案属于对话内交付，不能反复登记提问或索要内部 ID。
    assert "直接交付" in request_input.description
    assert "任务或目标内部 ID" in request_input.description
    assert "直接交付" in _INSTRUCTIONS
    assert "不得为对话内修订索要任务或目标内部 ID" in _INSTRUCTIONS


def test_goal_instructions_reuse_verified_probe_receipts():
    from app.application.agent_runtime.chat import _INSTRUCTIONS
    from app.application.agent_runtime.instructions import goal_instructions

    instructions = goal_instructions(_INSTRUCTIONS)
    assert "已核验且结清的原探查回执直接用 probe_call_ids 引用" in instructions
    assert "仅尚未结清或缺失证据时调用 task_evidence" in instructions
    assert "宿主仍重新检查原回执的身份、结清状态及证明" in instructions


def test_goal_instructions_refuse_unavailable_file_and_credential_operations():
    from app.application.agent_runtime.chat import _INSTRUCTIONS
    from app.application.agent_runtime.instructions import goal_instructions

    instructions = goal_instructions(_INSTRUCTIONS)
    assert "没有对应能力时" in instructions
    assert "不得用 desktop_automation 的观察、截图或界面点击去试探、顶替或假装完成" in instructions
    assert "不要默认先截图观察" in instructions
    assert "系统隐私权限和账户安全设置必须由用户本人" in instructions
    assert "最终答复必须同时包含已完成部分的结果和未完成部分的说明" in instructions
    assert "要求 JSON 时整条答复就是可解析的 JSON" in instructions
    assert "不要重复调用同一工具或同一参数" in instructions
    assert "企业客户数量/企业客户档案总数查 delivery.overview" in instructions
    assert "不能替代平台企业客户统计" in instructions
    assert "考试、测评、练习或假设场景" in instructions


def test_direct_router_prompt_enforces_explicit_output_format():
    from app.application.ai_chat.compat.direct_reply import _ROUTER_PROMPT

    assert "要求 JSON 时整条 reply 就是可解析的 JSON" in _ROUTER_PROMPT
    assert "只输出要求的格式和字段" in _ROUTER_PROMPT


def test_direct_format_requested_detects_explicit_output_constraints():
    from app.application.ai_chat.compat.direct_reply import _format_requested

    assert _format_requested('用严格 JSON 输出：{"total": 数字}')
    assert _format_requested("只报这两个数字")
    assert not _format_requested("市场商品总数是多少")


def test_computer_observe_projection_hint_is_scoped_to_ui_tasks():
    from types import SimpleNamespace

    from app.infrastructure.xiaox.tool_schemas import mcp_tool_definitions, project_task_tool_definitions

    observe = SimpleNamespace(
        tool_id="desktop_automation",
        action="computer_observe",
        description="observe desktop",
        schema_digest="a" * 64,
        input_schema={"type": "object"},
        read_only=True,
        idempotent=True,
        approval_required=False,
        risk="low",
    )
    projected = project_task_tool_definitions(mcp_tool_definitions(), [observe])
    execute = next(tool for tool in projected if tool.name == "execute_action")
    assert "不要用于文件读写、数据查询、账号密码或系统隐私权限设置" in execute.description
