"""Original SQL-task limits and observable progress, without external model calls."""

from concurrent.futures import ThreadPoolExecutor

import pytest

from app.application.agent_orchestrator.run_models import AgentRun
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.infrastructure.xiaox import binding as binding_module
from app.infrastructure.xiaox.binding import XiaoxBindingError, XiaoxBindingStore
from app.infrastructure.xiaox.tools import XiaoxToolBridge
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.test_application.test_xiaox_binding import make_binding
from tests.test_application.test_xiaox_tools import _bind_goal as _bind_goal
from tests.test_application.test_xiaox_tools import _invoke as _invoke
from tests.test_application.test_xiaox_tools import _make_bridge as _make_bridge
from tests.test_application.test_xiaox_tools import bridge_setup as bridge_setup
from tests.test_application.test_xiaox_workbook_write import workbook_runtime as workbook_runtime


@pytest.mark.parametrize("period", [1, 2, 4])
def test_repeated_discovery_stops_without_claiming_business_success(
    bridge_setup, monkeypatch, period
):
    state = bridge_setup
    # Catalog discovery has its own SDK/authority suite; isolate its empty result
    # here while retaining the actual authenticated bridge and SQL CAS counter.
    monkeypatch.setattr(
        "app.application.capability_catalog.authorized_tool_specs", lambda *a, **kw: {}
    )
    stopped = None
    for index in range(8 * period):
        try:
            result = state.bridge.invoke(
                state.grant.mcp_token,
                "capability_search",
                {"query": f"missing-tool-{index % period}"},
            )
        except XiaoxBindingError as error:
            stopped = error
            break
        assert result["capabilities"] == []
    assert stopped is not None and stopped.code == "tool_loop_detected"
    saved = state.store.get(state.run.run_id)
    limit = saved.metadata["tool_call_limit"]
    assert limit["reason"] == "tool_loop_detected"
    # 迁移自 OpenHands StuckDetector 的模式名，或宿主补充的“结果无新信息”信号。
    assert limit["signal"] in {
        "repeating_action_observation",
        "alternating_action_observation",
        "no_progress",
    }
    assert saved.metadata["calls"] == {} and saved.run.status == "running"
    with pytest.raises(XiaoxBindingError) as error:
        state.store.authenticate(state.grant.model_token, "model")
    assert error.value.code == "tool_loop_detected"
    with pytest.raises(XiaoxBindingError) as error:
        state.bridge.invoke(state.grant.mcp_token, "capability_search", {"query": "another"})
    assert error.value.code == "tool_loop_detected"


def test_repeated_pre_dispatch_rejections_stop_without_creating_children(bridge_setup, monkeypatch):
    state = bridge_setup
    monkeypatch.setattr(
        "app.application.capability_catalog.authorized_tool_specs", lambda *a, **kw: {}
    )
    for index in range(12):
        with pytest.raises(XiaoxBindingError) as caught:
            state.bridge.invoke(
                state.grant.mcp_token,
                "execute_action",
                {
                    "tool_id": "customers",
                    "action": "query",
                    "params": {},
                    "call_id": f"denied-{index}",
                    "schema_digest": "a" * 64,
                },
            )
        if caught.value.code == "tool_loop_detected":
            break
        assert caught.value.code == "permission_denied"
        assert caught.value.before_dispatch is True
    else:
        pytest.fail("repeated execution denial did not stop")
    saved = state.store.get(state.run.run_id)
    assert saved.metadata["tool_call_limit"]["reason"] == "tool_loop_detected"
    assert saved.metadata["calls"] == {}
    assert len(state.store.repository.list_recent()) == 1


def test_tool_count_is_atomic_and_survives_restart_and_new_grant(trusted_actor, monkeypatch):
    actor = trusted_actor()
    store, run, grant = make_binding(actor)
    monkeypatch.setattr(binding_module, "_MAX_TOOL_INVOCATIONS", 3)

    def admit(index):
        try:
            store.admit_tool_invocation(
                run.run_id,
                "task_evidence",
                {"call_id": str(index)},
                generation=grant.binding.metadata["generation"],
            )
            return "admitted"
        except XiaoxBindingError as error:
            return error.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(admit, range(5)))
    assert outcomes.count("admitted") == 3
    assert outcomes.count("tool_call_budget_exhausted") == 2
    store.close(run.run_id, "waiting_user")
    reopened = XiaoxBindingStore(SQLAlchemyAgentRunRepository(session_factory=actor.factory))
    renewed = reopened.create(run.run_id)
    assert renewed.binding.metadata["tool_invocation_count"] == 3
    with pytest.raises(XiaoxBindingError) as error:
        reopened.admit_tool_invocation(
            run.run_id, "capability_describe", {}, generation=renewed.binding.metadata["generation"]
        )
    assert error.value.code == "tool_call_budget_exhausted"
    assert reopened.get(run.run_id).metadata["tool_invocation_count"] == 3


def _observe(store, run, grant, index, *, value=1, status="completed", name="execute_action"):
    arguments = {"tool_id": "customers", "action": "query", "params": {}, "call_id": str(index)}
    result = {
        "task_id": f"task-{index}",
        "run_id": f"child-{index}",
        "child_updated_at": str(index),
        "success": status == "completed",
        "verified": status == "completed",
        "status": status,
        "tool_calls": [
            {
                "call_id": f"fresh-{index}",
                "tool_id": "customers",
                "action": "query",
                "params": {},
                "status": status,
                "output": {"success": True, "data": {"value": value}},
            }
        ],
    }
    store.admit_tool_invocation(
        run.run_id, name, arguments, generation=grant.binding.metadata["generation"]
    )
    store.observe_tool_result(
        run.run_id, name, arguments, result, generation=grant.binding.metadata["generation"]
    )


def test_fresh_read_call_ids_cannot_disguise_repeated_unchanged_results(trusted_actor):
    actor = trusted_actor()
    store, run, grant = make_binding(actor)
    for index in range(3):
        _observe(store, run, grant, index)
    reopened = XiaoxBindingStore(SQLAlchemyAgentRunRepository(session_factory=actor.factory))
    _observe(reopened, run, grant, 3)
    assert reopened.get(run.run_id).metadata["tool_call_limit"]["reason"] == "tool_loop_detected"
    assert not reopened.get(run.run_id).run.metadata.get("non_retryable")


def test_generic_read_preserves_original_sql_progress_budget(workbook_runtime):
    state = workbook_runtime
    description = state.bridge.invoke(
        state.grant.mcp_token,
        "capability_describe",
        {"tool_id": "excel_analysis", "action": "read"},
    )["capability"]
    params = {"file_path": state.upload["upload_id"], "header_row": 1}
    bridge = state.bridge
    for index in range(4):
        if index == 2:
            bridge = XiaoxToolBridge(
                XiaoxBindingStore(
                    SQLAlchemyAgentRunRepository(session_factory=state.actor.factory)
                ),
                state.bridge.orchestrator,
            )
        common = {"call_id": f"alias-read-{index}", "schema_digest": description["schema_digest"]}
        arguments = {
            **common, "tool_id": "excel_analysis", "action": "read", "params": params,
        }
        result = bridge.invoke(state.grant.mcp_token, "execute_action", arguments)
        assert result["success"] is True and result["verified"] is True, result
        assert result["status"] == "completed"
        child = state.repository.get(result["run_id"])
        assert child.user_id == str(state.actor.user_id)
        assert child.steps[0].tool_id == "excel_analysis" and child.steps[0].action == "read"
        assert child.steps[0].params == params
    saved = bridge.store.get(state.parent.run_id)
    assert saved.metadata["tool_invocation_count"] == 5  # One description, four actual reads.
    assert saved.metadata["tool_call_limit"]["reason"] == "tool_loop_detected"
    assert saved.metadata["tool_call_limit"]["signal"] == "repeating_action_observation"
    calls = saved.metadata["calls"]
    with pytest.raises(XiaoxBindingError) as error:
        bridge.invoke(
            state.grant.mcp_token,
            "execute_action",
            {**arguments, "call_id": "extra-read"},
        )
    assert error.value.code == "tool_loop_detected"
    assert bridge.store.get(state.parent.run_id).metadata["calls"] == calls
    assert bridge.store.get(state.parent.run_id).metadata["tool_invocation_count"] == 5


@pytest.mark.parametrize(
    "name", [
        "execute_excel_read", "execute_excel_structure", "execute_employee",
        "execute_market_overview", "execute_delivery_overview",
    ],
)
def test_retired_business_aliases_never_dispatch(bridge_setup, name):
    state = bridge_setup
    with pytest.raises(XiaoxBindingError) as error:
        state.bridge.invoke(state.grant.mcp_token, name, {"call_id": "old-call"})
    assert error.value.code == "unknown_tool"
    assert error.value.before_dispatch is True
    saved = state.store.get(state.run.run_id)
    assert saved.metadata.get("tool_invocation_count", 0) == 0
    assert saved.metadata["calls"] == {}
    assert len(state.store.repository.list_recent()) == 1


@pytest.mark.parametrize("tool_id, action", [
    ("excel_analysis", "read"), ("excel_analysis", "structure"), ("employee", "execute"),
])
def test_generic_action_cannot_accept_caller_supplied_authority(bridge_setup, tool_id, action):
    state = bridge_setup
    with pytest.raises(XiaoxBindingError) as error:
        state.bridge.invoke(state.grant.mcp_token, "execute_action", {
            "tool_id": tool_id, "action": action,
            "call_id": "identity-override", "params": {"tenant_id": 999},
        })
    assert error.value.code == "identity_override"
    assert state.store.get(state.run.run_id).metadata["calls"] == {}


def test_changing_business_results_do_not_trigger_loop_detection(trusted_actor):
    store, run, grant = make_binding(trusted_actor())
    for index in range(40):
        _observe(store, run, grant, index, value=index)
    saved = store.get(run.run_id)
    assert "tool_call_limit" not in saved.metadata
    assert len(saved.metadata["tool_observation_history"]) <= 32
    assert saved.metadata["tool_invocation_count"] == 40


def test_async_business_progress_breaks_repeated_descriptions_but_polling_is_bounded(trusted_actor):
    store, run, grant = make_binding(trusted_actor())
    for index in range(10):
        store.observe_tool_result(
            run.run_id,
            "capability_describe",
            {"tool_id": "customers", "action": "query"},
            {"success": True, "capability": {"input_schema": {}}},
            generation=grant.binding.metadata["generation"],
        )
        _observe(store, run, grant, index, status="running")
        for _ in range(10):
            _observe(store, run, grant, index, status="running", name="task_evidence")
        _observe(store, run, grant, index, value=index, name="task_evidence")
    saved = store.get(run.run_id)
    assert "tool_call_limit" not in saved.metadata
    assert saved.metadata["tool_invocation_count"] == 120


def test_unchanged_receipt_poll_keeps_budget_but_skips_full_snapshot_save(
    trusted_actor, monkeypatch
):
    from unittest.mock import Mock

    store, run, grant = make_binding(trusted_actor())
    generation = grant.binding.metadata["generation"]
    arguments = {"call_id": "original"}
    result = {
        "task_id": "original-task",
        "run_id": "original-child",
        "status": "running",
        "success": False,
        "verified": False,
    }
    store.admit_tool_invocation(
        run.run_id, "task_evidence", arguments, generation=generation
    )
    store.observe_tool_result(
        run.run_id, "task_evidence", arguments, result, generation=generation
    )
    store.admit_tool_invocation(
        run.run_id, "task_evidence", arguments, generation=generation
    )
    before = store.get(run.run_id)
    save = Mock(wraps=store.repository.save_in_session)
    monkeypatch.setattr(store.repository, "save_in_session", save)
    store.observe_tool_result(
        run.run_id, "task_evidence", arguments, result, generation=generation
    )
    after = store.get(run.run_id)
    assert after.metadata["tool_invocation_count"] == 2
    assert after.metadata == before.metadata
    save.assert_not_called()


def test_polling_unchanged_receipt_cannot_reset_a_discovery_loop(trusted_actor):
    store, run, grant = make_binding(trusted_actor())
    _observe(store, run, grant, 0, name="task_evidence")
    for _ in range(8):
        store.observe_tool_result(
            run.run_id,
            "capability_search",
            {"query": "same"},
            {"capabilities": []},
            generation=grant.binding.metadata["generation"],
        )
        _observe(store, run, grant, 0, name="task_evidence")
    assert store.get(run.run_id).metadata["tool_call_limit"]["reason"] == "tool_loop_detected"


def test_cancelled_task_cannot_admit_or_observe_late_results(trusted_actor):
    store, run, grant = make_binding(trusted_actor())
    store.admit_tool_invocation(
        run.run_id, "capability_search", {}, generation=grant.binding.metadata["generation"]
    )
    store.repository.request_task_control(run.run_id, "cancel", requested_by=run.user_id)
    with pytest.raises(XiaoxBindingError) as error:
        store.observe_tool_result(
            run.run_id,
            "capability_search",
            {},
            {"capabilities": []},
            generation=grant.binding.metadata["generation"],
        )
    assert error.value.code == "cancelled"
    with pytest.raises(XiaoxBindingError) as error:
        _observe(store, run, grant, 0)
    assert error.value.code == "cancelled"
    assert store.get(run.run_id).metadata["tool_invocation_count"] == 1
    assert "tool_observation_history" not in store.get(run.run_id).metadata


def test_legacy_sql_observation_digests_survive_restart_without_resetting_limits(trusted_actor):
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest, goal_answers

    actor = trusted_actor()
    store, run, grant = make_binding(actor)
    generation = grant.binding.metadata["generation"]
    store.claim_call(
        run.run_id,
        "original-pending-read",
        tool_id="customers",
        action="query",
        params={},
        read_only=True,
        cost_units=2,
        generation=generation,
    )
    legacy = [canonical_digest(["legacy-observation", index]) for index in range(2)]

    def persist_old_format(current, metadata):
        metadata.update(
            tool_observation_history=list(legacy),
            tool_observation_answers=canonical_digest(goal_answers(current)),
            tool_invocation_count=5,
            model_requests={"settled-before-upgrade": {"state": "completed", "cost_units": 7}},
        )
        current.metadata["ai_cost_units_total"] = 7

    store.update(run.run_id, persist_old_format)
    before = store.get(run.run_id)
    assert before.run.metadata["reserved_cost_units"] == 2
    reopened = XiaoxBindingStore(SQLAlchemyAgentRunRepository(session_factory=actor.factory))
    _observe(reopened, run, grant, 0)
    after = reopened.get(run.run_id)
    assert after.metadata["tool_observation_history"][:2] == legacy
    assert len(after.metadata["tool_observation_history"]) == 3
    assert isinstance(after.metadata["tool_observation_history"][-1], dict)
    assert after.metadata["tool_invocation_count"] == 6
    assert "tool_call_limit" not in after.metadata
    assert after.metadata["calls"] == before.metadata["calls"]
    assert after.metadata["model_requests"] == before.metadata["model_requests"]
    assert after.run.metadata["reserved_cost_units"] == 2
    assert after.run.metadata["ai_cost_units_total"] == 7

    # Legacy digests cannot supply invented events, but fresh repeated facts
    # must still trip the new detector after the normal four observations.
    for index in range(1, 4):
        _observe(reopened, run, grant, index)
    stopped = reopened.get(run.run_id)
    assert stopped.metadata["tool_call_limit"]["signal"] == "repeating_action_observation"
    assert stopped.metadata["tool_observation_history"][:2] == legacy
    assert stopped.metadata["tool_invocation_count"] == 9
    assert stopped.metadata["calls"] == before.metadata["calls"]
    assert stopped.metadata["model_requests"] == before.metadata["model_requests"]
    assert stopped.run.metadata["reserved_cost_units"] == 2
    assert stopped.run.metadata["ai_cost_units_total"] == 7
    with pytest.raises(XiaoxBindingError) as error:
        _observe(reopened, run, grant, 4)
    assert error.value.code == "tool_loop_detected"
    assert reopened.get(run.run_id).metadata["tool_invocation_count"] == 9


@pytest.mark.parametrize("reason", ["tool_loop_detected", "tool_call_budget_exhausted"])
def test_legacy_history_never_clears_an_existing_sql_stop(trusted_actor, reason):
    actor = trusted_actor()
    store, run, grant = make_binding(actor)
    legacy = ["a" * 64]
    limit = {"reason": reason, "used_tool_calls": 17}
    store.update(
        run.run_id,
        lambda current, metadata: metadata.update(
            tool_observation_history=list(legacy),
            tool_invocation_count=17,
            tool_call_limit=dict(limit),
        ),
    )
    reopened = XiaoxBindingStore(SQLAlchemyAgentRunRepository(session_factory=actor.factory))
    with pytest.raises(XiaoxBindingError) as error:
        _observe(reopened, run, grant, 0)
    assert error.value.code == reason
    with pytest.raises(XiaoxBindingError) as poll:
        reopened.observe_model_turn(grant.model_token)
    assert poll.value.code == reason
    saved = reopened.get(run.run_id)
    assert saved.metadata["tool_observation_history"] == legacy
    assert saved.metadata["tool_call_limit"] == limit
    assert saved.metadata["tool_invocation_count"] == 17


def test_request_input_is_durable_and_blocks_additional_actions(bridge_setup):
    setup = bridge_setup
    result = _invoke(
        setup.bridge, setup.grant.mcp_token, "request_input", {"question": "请提供客户名称"}
    )
    assert result["needs_user_input"] is True
    assert (
        setup.store.get(setup.run.run_id).metadata["waiting_input"]["question"] == "请提供客户名称"
    )
    with pytest.raises(XiaoxBindingError) as error:
        _invoke(
            setup.bridge,
            setup.grant.mcp_token,
            "execute_action",
            {
                "call_id": "read",
                "tool_id": "customers",
                "action": "query",
                "params": {},
            },
        )
    assert error.value.code == "waiting_user"


def test_employee_gate_cannot_be_lost_or_override_actor_permissions(bridge_setup):
    setup = bridge_setup
    setup.store.update(
        setup.run.run_id,
        lambda run, metadata: metadata["runtime_config"].update(gate_required=True),
    )
    args = {"call_id": "gated", "tool_id": "customers", "action": "query", "params": {}}
    with pytest.raises(XiaoxBindingError) as error:
        _invoke(setup.bridge, setup.grant.mcp_token, "execute_action", args)
    assert error.value.code == "gate_required"
    setup.bridge.gate = lambda tool, action, params: {"ok": False, "reason": "workspace blocked"}
    with pytest.raises(XiaoxBindingError) as error:
        _invoke(setup.bridge, setup.grant.mcp_token, "execute_action", args)
    assert error.value.code == "gate_denied"
    setup.bridge.gate = lambda tool, action, params: {"ok": True}
    with pytest.raises(XiaoxBindingError) as error:
        _invoke(
            setup.bridge,
            setup.grant.mcp_token,
            "execute_action",
            {
                **args,
                "tool_id": "materials",
                "action": "list",
            },
        )
    assert error.value.code == "permission_denied"
    assert setup.store.get(setup.run.run_id).metadata["calls"] == {}


def test_private_bridge_rejects_a_valid_token_for_another_run(bridge_setup):
    setup = bridge_setup
    other = AgentRun(user_id=setup.run.user_id, message="another task", status="running")
    other.metadata["runtime_context"] = setup.actor.context
    _bind_goal(other)
    setup.store.repository.save(other)
    other_grant = setup.store.create(other.run_id)
    bridge = XiaoxToolBridge(
        setup.store,
        setup.bridge.orchestrator,
        gate=lambda *args: {"ok": True},
        run_id=setup.run.run_id,
    )
    with pytest.raises(XiaoxBindingError) as error:
        _invoke(bridge, other_grant.mcp_token, "request_input", {"question": "new question"})
    assert error.value.code == "scope_conflict"
    assert "waiting_input" not in setup.store.get(other.run_id).metadata


def test_waiting_approval_blocks_new_business_actions(bridge_setup):
    setup = bridge_setup
    _invoke(
        setup.bridge,
        setup.grant.mcp_token,
        "execute_action",
        {
            "call_id": "pending",
            "tool_id": "customers",
            "action": "create",
            "params": {"unit_name": "fixture"},
        },
    )
    with pytest.raises(XiaoxBindingError) as error:
        _invoke(
            setup.bridge,
            setup.grant.mcp_token,
            "execute_action",
            {
                "call_id": "second",
                "tool_id": "customers",
                "action": "query",
                "params": {},
            },
        )
    assert error.value.code == "waiting_user"
    assert len(setup.store.repository.list_recent()) == 2


def test_receipt_cannot_substitute_different_parameters(bridge_setup):
    setup = bridge_setup
    receipt = _invoke(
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
    child = setup.store.repository.get(receipt["run_id"])
    child.steps[0].params = {"unit_name": "changed-after-approval"}
    child.metadata["plan"]["nodes"][0]["params"] = child.steps[0].params
    setup.store.repository.save(child)
    with pytest.raises(XiaoxBindingError) as error:
        _invoke(setup.bridge, setup.grant.mcp_token, "task_evidence", {"call_id": "write"})
    assert error.value.code == "evidence_mismatch"


def test_revoke_after_child_is_saved_prevents_dispatch(bridge_setup, monkeypatch):
    setup = bridge_setup
    original = setup.store.record_call
    dispatched = []

    def record(*args, **kwargs):
        result = original(*args, **kwargs)
        if kwargs.get("child_run_id") and kwargs.get("receipt") is None:
            setup.store.close(setup.run.run_id, "cancelled")
        return result

    monkeypatch.setattr(setup.store, "record_call", record)
    monkeypatch.setattr(setup.bridge.orchestrator, "execute_dispatched_run", dispatched.append)
    with pytest.raises(XiaoxBindingError):
        _invoke(
            setup.bridge,
            setup.grant.mcp_token,
            "execute_action",
            {
                "call_id": "read",
                "tool_id": "customers",
                "action": "query",
                "params": {},
            },
        )
    assert dispatched == []
    call = setup.store.get(setup.run.run_id).metadata["calls"]["read"]
    assert setup.store.repository.get(call["child_run_id"]).status == "cancelled"


def test_projected_customer_read_returns_original_business_receipt(trusted_actor, monkeypatch, tmp_path):
    setup = _make_bridge(
        trusted_actor, monkeypatch, tmp_path, kind="read",
        customer_names=("fixture-customer",), message="查询客户档案",
    )
    tools = {tool.name: tool for tool in setup.bridge.list_tool_definitions(setup.grant.mcp_token)}
    assert "execute_read" in tools
    arguments = {"tool_id": "customers", "action": "query", "params": {"keyword": "fixture-customer"}}
    def unexpected_search(*args, **kwargs):
        pytest.fail("an already published read must not rerank the capability catalogue")

    monkeypatch.setattr(XiaoxToolBridge, "_task_specs", unexpected_search)
    reopened = XiaoxToolBridge(
        XiaoxBindingStore(setup.store.repository), setup.bridge.orchestrator
    )
    first = reopened.invoke(setup.grant.mcp_token, "execute_read", arguments)
    assert first["verified"] is True, first
    assert first["call_id"].startswith("read_")
    second = setup.bridge.invoke(setup.grant.mcp_token, "execute_read", arguments)
    assert second["call_id"] == first["call_id"]
    assert second["run_id"] == first["run_id"]
    generic = setup.bridge.invoke(setup.grant.mcp_token, "execute_action", arguments)
    assert generic["call_id"] == first["call_id"] and generic["run_id"] == first["run_id"]
    parent = setup.store.get(setup.run.run_id)
    assert len(parent.metadata["calls"]) == 1
    assert parent.run.metadata.get("reserved_cost_units", 0) == 0



def test_projected_read_validation_refusal_retains_identity_without_dispatch(
    trusted_actor, monkeypatch, tmp_path
):
    setup = _make_bridge(
        trusted_actor, monkeypatch, tmp_path, kind="read",
        customer_names=("fixture-customer",), message="查询客户档案",
    )
    tools = {tool.name: tool for tool in setup.bridge.list_tool_definitions(setup.grant.mcp_token)}
    assert "execute_read" in tools
    result = setup.bridge.invoke(
        setup.grant.mcp_token,
        "execute_read",
        {"tool_id": "customers", "action": "query", "params": {"keyword": ["invalid"]}},
    )
    assert result["status"] == "not_started"
    assert result["error_code"] == "schema_validation_failed"
    assert result["call_id"].startswith("read_")
    assert setup.store.get(setup.run.run_id).metadata["calls"] == {}



def test_tool_schema_diagnostics_run_only_after_rejection(bridge_setup, monkeypatch):
    from app.infrastructure.xiaox import tools as xiaox_tools

    setup = bridge_setup
    diagnostics = []
    original = xiaox_tools.action_schema_violation

    def trace_diagnostic(spec, params):
        diagnostics.append((spec.tool_id, spec.action))
        return original(spec, params)

    monkeypatch.setattr(xiaox_tools, "action_schema_violation", trace_diagnostic)
    description = setup.bridge.invoke(
        setup.grant.mcp_token, "capability_describe",
        {"tool_id": "customers", "action": "query"},
    )
    args = {
        "tool_id": "customers", "action": "query",
        "schema_digest": description["capability"]["schema_digest"],
    }
    result = setup.bridge.invoke(
        setup.grant.mcp_token, "execute_action",
        {**args, "params": {"keyword": "direct"}, "call_id": "valid"},
    )
    assert result["verified"] is True, result
    assert diagnostics == []
    rejected = setup.bridge.invoke(
        setup.grant.mcp_token, "execute_action",
        {**args, "params": {"keyword": ["not a string"]}, "call_id": "invalid"},
    )
    assert rejected["status"] == "not_started"
    assert rejected["error_code"] == "schema_validation_failed"
    assert rejected["schema_violation"]["validator"] == "type"
    assert diagnostics == [("customers", "query")]
    assert set(setup.store.get(setup.run.run_id).metadata["calls"]) == {"valid"}


def test_unprojected_action_is_not_started_and_creates_no_child(bridge_setup):
    setup = bridge_setup
    result = setup.bridge.invoke(
        setup.grant.mcp_token, "execute_read",
        {"tool_id": "customers", "action": "create", "params": {"unit_name": "fixture"}},
    )
    assert result["status"] == "not_started"
    assert result["error_code"] == "capability_not_projected"
    assert "next_call" not in result
    assert result["retryable"] is False
    assert setup.store.get(setup.run.run_id).metadata["calls"] == {}


def test_independent_customer_queries_reach_real_dispatch_concurrently(bridge_setup, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    setup = bridge_setup
    # Both reads have a nonzero cost. Only a budgeted parent may overlap them.
    monkeypatch.setenv("XCAGI_XIAOX_PARALLEL_READ_LIMIT", "2")
    setup.store.update(
        setup.run.run_id,
        lambda parent, _metadata: parent.metadata.update(
            ai_cost_budget_units=10 + parent.metadata.get("ai_cost_units_total", 0)
        ),
    )
    description = setup.bridge.invoke(
        setup.grant.mcp_token,
        "capability_describe",
        {"tool_id": "customers", "action": "query"},
    )
    digest = description["capability"]["schema_digest"]
    original_dispatch = setup.bridge.orchestrator.execute_dispatched_run
    both_dispatched = Barrier(2)

    def overlapping_dispatch(run_id):
        both_dispatched.wait(timeout=15)
        return original_dispatch(run_id)

    monkeypatch.setattr(setup.bridge.orchestrator, "execute_dispatched_run", overlapping_dispatch)

    def query(keyword):
        return setup.bridge.invoke(
            setup.grant.mcp_token,
            "execute_action",
            {
                "call_id": f"independent-{keyword}",
                "tool_id": "customers",
                "action": "query",
                "schema_digest": digest,
                "params": {"keyword": keyword},
            },
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(query, keyword) for keyword in ("lookup", "refine")]
        receipts = [job.result(timeout=60) for job in jobs]
    assert all(row["verified"] and row["status"] == "completed" for row in receipts)
    assert len({row["run_id"] for row in receipts}) == 2
    saved = setup.store.get(setup.run.run_id)
    assert len(saved.metadata["calls"]) == 2
    assert all(row["reservation_state"] == "settled" for row in saved.metadata["calls"].values())
    assert saved.run.metadata["reserved_cost_units"] == 0


@pytest.mark.parametrize("change", ["generation", "digest", "cleared", "malformed"])
def test_read_projection_rejects_stale_publication(trusted_actor, monkeypatch, tmp_path, change):
    setup = _make_bridge(
        trusted_actor, monkeypatch, tmp_path, kind="read",
        customer_names=("fixture-customer",), message="查询客户档案",
    )
    args = {"tool_id": "customers", "action": "query", "params": {}}
    assert "execute_read" in {
        tool.name for tool in setup.bridge.list_tool_definitions(setup.grant.mcp_token)
    }
    if change == "cleared":
        monkeypatch.setattr(XiaoxToolBridge, "_task_specs", lambda *args: [])
        assert "execute_read" not in {
            tool.name for tool in setup.bridge.list_tool_definitions(setup.grant.mcp_token)
        }
    else:
        def invalidate(_run, metadata):
            snapshot = metadata["published_contracts"]
            if change == "generation":
                snapshot["generation"] -= 1
            elif change == "malformed":
                snapshot["read_entries"] = []
            else:
                snapshot["entries"] = dict.fromkeys(snapshot["entries"], "0" * 64)

        setup.store.update(setup.run.run_id, invalidate)
    rejected = setup.bridge.invoke(setup.grant.mcp_token, "execute_read", args)
    assert rejected["status"] == "not_started"
    assert rejected["error_code"] == (
        "schema_changed" if change == "digest" else "capability_not_projected"
    )
    assert setup.store.get(setup.run.run_id).metadata["calls"] == {}


def test_discovery_alone_does_not_publish_task_read_projection(bridge_setup):
    setup = bridge_setup
    description = setup.bridge.invoke(
        setup.grant.mcp_token, "capability_describe",
        {"tool_id": "customers", "action": "query"},
    )
    assert description["success"] is True
    rejected = setup.bridge.invoke(
        setup.grant.mcp_token, "execute_read",
        {"tool_id": "customers", "action": "query", "params": {}},
    )
    assert rejected["error_code"] == "capability_not_projected"
    assert setup.store.get(setup.run.run_id).metadata["calls"] == {}
    corrected = rejected["next_call"]
    assert corrected["name"] == "execute_action"
    result = setup.bridge.invoke(setup.grant.mcp_token, corrected["name"], corrected["arguments"])
    assert result["verified"] is True
    assert len(setup.store.get(setup.run.run_id).metadata["calls"]) == 1


@pytest.mark.parametrize("mixed,limit", [(False, 6), (True, 6), (False, 3)])
def test_varying_discovery_and_failed_execution_cannot_replenish_progress(trusted_actor, mixed, limit):
    from app.application.agent_runtime.verification_budget import INTERACTIVE_BUDGET_KEY

    actor = trusted_actor()
    store, run, grant = make_binding(actor)
    generation = grant.binding.metadata["generation"]
    if limit == 3:
        store.update(run.run_id, lambda parent, _: parent.metadata.update({INTERACTIVE_BUDGET_KEY: {"tool_calls": 12}}))
    for index in range(limit):
        name = "execute_action" if mixed and index % 2 else "capability_search"
        arguments = {"query": f"variant-{index}", "call_id": f"call-{index}"}
        result = (
            {"success": False, "status": "not_started", "error_code": f"failure-{index}"}
            if name == "execute_action"
            else {"success": True, "capabilities": [{"tool_id": f"candidate-{index}"}]}
        )
        store.admit_tool_invocation(run.run_id, name, arguments, generation=generation)
        store.observe_tool_result(run.run_id, name, arguments, result, generation=generation)
    reopened = XiaoxBindingStore(SQLAlchemyAgentRunRepository(session_factory=actor.factory))
    saved = reopened.get(run.run_id)
    assert saved.metadata["tool_call_limit"]["reason"] == "tool_loop_detected"
    assert saved.metadata["tool_call_limit"]["consecutive_without_business_progress"] == limit
    assert saved.metadata["calls"] == {}
    with pytest.raises(XiaoxBindingError) as error:
        reopened.authenticate(grant.model_token, "model")
    assert error.value.code == "tool_loop_detected"


def test_interactive_call_budget_is_durable_and_does_not_reset(trusted_actor):
    from app.application.agent_runtime.verification_budget import (
        INTERACTIVE_BUDGET_KEY,
        interactive_query_budget,
    )
    from app.infrastructure.billing.model_usage import estimate_llm_cost_units

    actor = trusted_actor()
    store, run, grant = make_binding(actor)
    budget = interactive_query_budget(32_000)
    assert budget == {
        "tool_calls": 12,
        "model_calls": 12,
        "active_seconds": 120,
        "cost_units": 6 * estimate_llm_cost_units(total_tokens=32_000),
    }
    store.update(
        run.run_id,
        lambda parent, _metadata: parent.metadata.update({INTERACTIVE_BUDGET_KEY: budget}),
    )
    for index in range(12):
        _observe(store, run, grant, index, value=index)
    store.close(run.run_id, "waiting_user")
    reopened = XiaoxBindingStore(SQLAlchemyAgentRunRepository(session_factory=actor.factory))
    renewed = reopened.create(run.run_id)
    assert renewed.binding.metadata["tool_invocation_count"] == 12
    assert renewed.binding.run.metadata[INTERACTIVE_BUDGET_KEY] == budget
    with pytest.raises(XiaoxBindingError) as error:
        reopened.admit_tool_invocation(
            run.run_id, "execute_action", {}, generation=renewed.binding.metadata["generation"]
        )
    assert error.value.code == "tool_call_budget_exhausted"


def test_followup_projects_authorized_customer_read_without_discovery(trusted_actor, monkeypatch, tmp_path):
    setup = _make_bridge(
        trusted_actor, monkeypatch, tmp_path, kind="read", customer_names=("fixture-customer",),
        message="现在呢", history=[{"role": "user", "content": "查询客户档案"},
                                {"role": "assistant", "content": "未完成"}],
    )
    token = setup.grant.mcp_token
    setup.bridge.list_tool_definitions(token)
    result = setup.bridge.invoke(token, "execute_read", {"tool_id": "customers", "action": "query", "params": {}})
    assert result["verified"] is True
    assert len(setup.store.get(setup.run.run_id).metadata["calls"]) == 1
