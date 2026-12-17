"""Real Agent approval, execution and authenticated session with a simulated browser."""

from __future__ import annotations

import copy

import pytest

from app.application.agent_orchestrator.run_repository import InMemoryAgentRunRepository
from app.application.computer_use import ComputerUseService
from app.application.workflow.workflow_types import PlanGraph, WorkflowNode
from tests.fixtures.computer_use_runtime import agent_setup as agent_setup
from tests.fixtures.computer_use_runtime import trusted_actor as trusted_actor


@pytest.mark.parametrize("enabled", [False, True])
def test_canonical_catalog_only_advertises_physical_actions_on_enabled_host(
    monkeypatch, enabled, trusted_actor
):
    from app.application.capability_catalog import authorized_tool_specs, workflow_registry
    from app.application.workflow.planning_graph_policy import filter_registry_for_profile

    monkeypatch.setenv("XCAGI_COMPUTER_USE_ENABLED", str(int(enabled)))
    actor = trusted_actor(role="admin", tier="admin")
    registry = workflow_registry()
    original = registry["desktop_automation"]["actions"]
    planner_registry = filter_registry_for_profile(registry, "pro_default")
    filtered = planner_registry["desktop_automation"]["actions"]
    offered = {
        action: spec
        for (tool, action), spec in authorized_tool_specs(actor.context).items()
        if tool == "desktop_automation"
    }
    physical = {"computer_observe", "computer_execute"}
    retained = {"list", "open_app", "computer_status", "computer_stop", "computer_result"}
    assert physical <= original.keys()
    assert retained <= offered.keys()
    assert physical.intersection(offered) == (physical if enabled else set())
    if enabled:
        assert offered["computer_execute"].risk == "high"
        assert offered["computer_execute"].idempotent is False
    assert all(filtered[action] == original[action] for action in filtered)


class FakeBrowser:
    def __init__(self, *, verified: bool, repository: InMemoryAgentRunRepository):
        self.verified = verified
        self.repository = repository
        self.calls = []

    def validate(self, steps, verification):
        assert steps == [{"action": "navigate", "url": "https://example.com"}]
        assert verification == {"kind": "url", "expected": "https://example.com/"}

    def execute(self, steps, verification, *, cancelled):
        from app.domain.browser_receipt import observed_assertion

        # Read the actual persisted run while executing, rather than injecting
        # an approval-shaped object into ComputerUseService._approved.
        runs = self.repository.list_recent(user_id="7")
        assert len(runs) == 1
        persisted = runs[0]
        assert persisted.status == "running"
        assert persisted.steps[0].status == "running"
        assert persisted.metadata["approval_receipt"]["approved_by"] == "reviewer"
        assert persisted.metadata["approval_receipt"]["step_id"] == persisted.steps[0].step_id
        assert cancelled() is False
        self.calls.append((copy.deepcopy(steps), copy.deepcopy(verification), persisted.run_id))
        return {
            "success": self.verified,
            "verified": self.verified,
            "executed": True,
            "steps_completed": 1,
            "status": "verified" if self.verified else "needs_verification",
            "verification": observed_assertion(
                verification,
                "https://example.com/" if self.verified else "https://example.com/unfinished",
            ),
        }


@pytest.mark.parametrize("verified", [True, False], ids=["verified", "needs_reconciliation"])
def test_computer_use_runs_only_after_persisted_agent_approval(
    agent_setup, tmp_path, monkeypatch, verified
):
    agent, repository, actor_context = agent_setup
    browser = FakeBrowser(verified=verified, repository=repository)
    monkeypatch.setattr(ComputerUseService, "_browser", staticmethod(lambda: browser))
    params = {
        "request_id": "approved-browser-effect",
        "target": "browser",
        "steps": [{"action": "navigate", "url": "https://example.com"}],
        "verification": {"kind": "url", "expected": "https://example.com/"},
    }
    context = {**actor_context, "source": "computer-use-agent-contract"}
    plan = PlanGraph(
        plan_id="computer-use-approval-contract",
        intent="computer_use",
        nodes=[
            WorkflowNode(
                node_id="browser_task",
                tool_id="desktop_automation",
                action="computer_execute",
                params=copy.deepcopy(params),
                risk="high",
                idempotent=False,
            )
        ],
    )
    waiting = agent.start_run_from_plan(
        user_id="7", message="在授权浏览器完成任务并验证结果", plan=plan, runtime_context=context
    )
    assert waiting.status == "waiting_user", waiting.to_dict()
    assert waiting.steps[0].status == "waiting_user"
    assert waiting.tool_calls == [] and browser.calls == []
    service = ComputerUseService(tmp_path / "computer-use")
    execution_context = {**context, "run_id": waiting.run_id, "step_id": waiting.steps[0].step_id}
    premature = service.invoke("computer_execute", params, execution_context)
    assert premature["error_code"] == "computer_permission_denied"
    assert browser.calls == []

    completed = agent.continue_run(
        waiting.run_id, approved_by="reviewer", approved_step_id=waiting.steps[0].step_id
    )
    assert completed is not None
    assert len(browser.calls) == 1, completed.to_dict()
    assert completed.run_id == waiting.run_id == browser.calls[0][2]
    assert len(completed.tool_calls) == 1
    assert "step.approved" in [event.event_type for event in completed.events]
    if verified:
        assert completed.steps[0].output["verified"] is True
        assert completed.status == "completed", (
            completed.error,
            completed.final_output,
            [(event.event_type, event.data) for event in completed.events[-5:]],
        )
        assert completed.steps[0].status == completed.tool_calls[0].status == "completed"
        assert completed.final_output["node_outputs"]["browser_task"]["success"] is True
    else:
        assert completed.status != "completed"
        assert completed.steps[0].status == "failed"
        # The existing executor preserves uncertain physical effects in its
        # reconciliation envelope rather than reporting a completed step.
        evidence = completed.steps[0].output.get(
            "reconciliation_evidence", completed.steps[0].output
        )
        assert evidence["verified"] is False
        assert evidence["status"] == "needs_verification"
        assert evidence["steps_completed"] == 1
        assert completed.metadata["non_retryable"] is True
        assert completed.metadata["recovery"]["state"] == "manual_reconciliation_required"
        assert completed.steps[0].output["reconciliation_required"] is True

    # Retrying the continuation or replaying the original request retrieves the
    # saved evidence; neither path may repeat a physical browser input.
    again = agent.continue_run(waiting.run_id, approved_by="reviewer")
    assert again.run_id == waiting.run_id
    assert again.status == completed.status
    replay = service.invoke("computer_execute", params, execution_context)
    assert replay["replayed"] is True
    assert replay["verified"] is verified
    assert len(browser.calls) == 1
    stored = repository.get(waiting.run_id)
    assert stored.status == completed.status
    assert len(stored.tool_calls) == 1


@pytest.mark.parametrize(
    ("retarget", "first_running", "confirmed_running"),
    [
        pytest.param(False, True, True, id="approved-app"),
        pytest.param(False, False, True, id="delayed-start"),
        pytest.param(False, None, True, id="first-probe-unavailable"),
        pytest.param(False, False, False, id="accepted-but-not-running"),
        pytest.param(True, False, False, id="profile-changed"),
    ],
)
def test_open_app_uses_approved_profile_without_computer_input_opt_in(
    agent_setup, monkeypatch, retarget, first_running, confirmed_running
):
    from app.application.agent_orchestrator import task_execution_repository
    from app.application.agent_orchestrator.result_verification import verified_step_output
    from app.application.agent_orchestrator.verification_recovery import reverify_run
    from app.desktop_automation.drivers import MacDriver

    agent, repository, context = agent_setup
    queue = task_execution_repository.InMemoryTaskExecutionRepository(run_repository=repository)
    monkeypatch.setattr(task_execution_repository, "get_task_execution_repository", lambda: queue)
    monkeypatch.setenv("XCAGI_COMPUTER_USE_ENABLED", "0")
    monkeypatch.delenv("XCAGI_COMPUTER_USE_USER_ID")
    launched = []
    probes = []
    monkeypatch.setattr(MacDriver, "is_available", lambda self: True)
    monkeypatch.setattr(MacDriver, "accessibility_trusted", lambda self: False)

    def is_running(self, bundle):
        assert launched == [bundle]
        probes.append(bundle)
        if len(probes) == 1:
            if first_running is None:
                raise OSError("process observation unavailable")
            return first_running
        return confirmed_running

    def launch(self, bundle):
        launched.append(bundle)
        return {"success": True, "error": None}

    monkeypatch.setattr(MacDriver, "open_app", launch)
    monkeypatch.setattr(MacDriver, "is_running", is_running)
    service = ComputerUseService()
    params = {"app_id": "ledger"}
    service.register_profile({**params, "mac_bundle_id": "com.example.Ledger"})
    plan = PlanGraph(
        plan_id="launch-ledger",
        intent="desktop_app",
        nodes=[
            WorkflowNode(
                node_id="launch",
                tool_id="desktop_automation",
                action="open_app",
                params=params,
                risk="medium",
                idempotent=False,
            )
        ],
    )
    waiting = agent.start_run_from_plan(
        user_id="7", message="打开已登记应用", plan=plan, runtime_context=context
    )
    assert waiting.status == "waiting_user" and not launched, waiting.to_dict()
    step_id = waiting.steps[0].step_id
    premature = service.invoke(
        "open_app", params, {**context, "run_id": waiting.run_id, "step_id": step_id}
    )
    assert not premature["success"] and not launched
    if retarget:
        service.register_profile({**params, "mac_bundle_id": "com.example.Other"})
    result = agent.continue_run(waiting.run_id, approved_by="reviewer", approved_step_id=step_id)
    assert result is not None
    if retarget:
        assert not launched and not probes and result.status != "completed", result.to_dict()
    else:
        receipt = result.steps[0].output
        assert receipt["success"] is True and receipt["launch_accepted"] is True
        assert receipt["running"] is first_running
        assert receipt["message"] == "系统已接收应用启动请求"
        assert launched == ["com.example.Ledger"] and len(probes) >= 2
        if confirmed_running:
            assert result.status == "completed", result.to_dict()
            verified = verified_step_output(result, result.steps[0])
            assert verified["running"] is True
            assert verified["execution_receipt"]["running"] is first_running
        else:
            assert result.status == "blocked", result.to_dict()
            verification = result.tool_calls[0].metadata["verification"]
            assert verification["status"] == "inconclusive"
            assert verification["code"] == "result_surface_postcondition_unmet"
            previous_probes = len(probes)
            reread = reverify_run(repository, result.run_id, runtime_context=context)
            assert reread.status == "blocked" and len(probes) > previous_probes
            assert reread.tool_calls[0].metadata["verification"]["accepted"] is False
    agent.continue_run(waiting.run_id, approved_by="reviewer", approved_step_id=step_id)
    assert len(launched) == int(not retarget)


@pytest.fixture
def desktop_actor(tmp_path, monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.pool import NullPool

    from app.desktop_runtime.desktop_runtime_paths import sqlite_database_url
    from tests.fixtures.backend_ci_isolation import trusted_actors_on_engine

    monkeypatch.setenv("XCAGI_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("XCAGI_DESKTOP_MODE", "1")
    engine = create_engine(sqlite_database_url(tmp_path), poolclass=NullPool)
    yield from trusted_actors_on_engine(engine, monkeypatch)


@pytest.mark.parametrize("role", ["admin", "user"])
def test_native_consent_scopes_the_real_agent_to_one_desktop_login(
    desktop_actor, monkeypatch, tmp_path, role
):
    import asyncio
    import hmac
    from unittest.mock import AsyncMock

    from app.application import desktop_consent as consent
    from app.application.agent_orchestrator.run_models import AgentStep
    from app.application.agent_orchestrator.run_repair import RunRepair
    from app.application.capability_catalog import authorized_tool_specs
    from app.fastapi_routes import desktop_automation, workspace_prefs_routes
    from app.fastapi_routes.desktop_automation import DesktopConsent

    def desktop_control(body, request):
        return asyncio.run(desktop_automation.desktop_control(body, request))

    current = {"owner_id": "tenant:9", "level": 6, "effective_autonomy_level": 3}
    monkeypatch.setattr(workspace_prefs_routes, "get_enterprise_intelligence", AsyncMock(return_value=current))
    platform = AsyncMock(return_value=3)
    monkeypatch.setattr(consent, "platform_level", platform)

    monkeypatch.setattr(consent, "_pending", None)
    monkeypatch.setenv("XCAGI_DESKTOP_WORKSPACE_TOKEN", "test-host")
    for key in ("USER_ID", "TENANT_ID", "ENABLED"):
        monkeypatch.delenv("XCAGI_COMPUTER_USE_" + key, raising=False)
    actor = desktop_actor(user_id=7, tenant_id=9, role=role, tier="admin")
    if role == "user":
        from app.application.agent_orchestrator.runtime_context import request_runtime_context
        from app.application.desktop_admin_gate import local_admin_request
        from app.db.models.user import Session

        monkeypatch.setattr("app.application.desktop_admin_gate.local_admin_request",
                            type(local_admin_request)("local_admin_request", default=True))
        with actor.factory.begin() as db:
            row = db.get(Session, actor.session_row_id)
            row.account_kind, row.market_is_admin, row.market_user_id = "admin", True, 41
            row.tenant_id, row.market_access_token = 9, "fixture"
        actor.context = request_runtime_context(actor.request)
        assert ("desktop_automation", "computer_status") not in authorized_tool_specs(actor.context)
    other = desktop_actor(user_id=8, tenant_id=9, role="admin", tier="admin")
    actor.request.scope["client"] = ("127.0.0.1", 1234)
    service = ComputerUseService(tmp_path)
    assert not service.invoke("computer_status", {}, actor.context)["success"]

    observe = AgentStep(node_id="n", tool_id="desktop_automation", action="computer_observe", risk="low", idempotent=False)
    full = dict(actor.context, chat_approval_mode="full")
    assert not RunRepair.can_auto_execute(observe, full)
    from fastapi import HTTPException

    assert desktop_control(DesktopConsent(action="state"), actor.request)["level"] == 3
    with pytest.raises(HTTPException, match="L4"):
        desktop_control(DesktopConsent(action="prepare"), actor.request)
    current["effective_autonomy_level"] = platform.return_value = 4
    challenge = desktop_control(DesktopConsent(action="prepare"), actor.request)["challenge"]
    signature = hmac.digest(b"test-host", f"xcagi-control-v1:{challenge}".encode(), "sha256").hex()
    allow = DesktopConsent(action="allow", signature=signature)
    assert desktop_control(allow, actor.request)["active"]
    if role == "user":
        assert RunRepair.can_auto_execute(observe, full)
        assert not RunRepair.can_auto_execute(observe, actor.context)
        assert not RunRepair.can_auto_execute(observe, dict(full, _credential_authorization={}))
        assert not RunRepair.can_auto_execute(observe, dict(other.context, chat_approval_mode="full"))
        inputs = copy.copy(observe)
        inputs.action, inputs.risk = "computer_execute", "high"
        inputs.params = {"target": "desktop", "request_id": "task", "snapshot_id": "observation",
                         "steps": [{"action": "press", "keys": ["esc"]}]}
        active = dict(full, source="xiaox_runtime", parent_run_id="parent")
        assert not RunRepair.can_auto_execute(inputs, active)  # legacy grant excludes automatic input
        challenge = desktop_control(DesktopConsent(action="prepare"), actor.request)["challenge"]
        signature = hmac.digest(b"test-host", f"xcagi-admin-input-v2:{challenge}".encode(), "sha256").hex()
        assert desktop_control(DesktopConsent(action="allow", signature=signature), actor.request)["active"]
        assert RunRepair.can_auto_execute(inputs, active)
        assert not RunRepair.can_auto_execute(inputs, full)
        for mode in ("manual", "auto"):
            assert not RunRepair.can_auto_execute(inputs, dict(active, chat_approval_mode=mode))
        assert not RunRepair.can_auto_execute(inputs, dict(active, _credential_authorization={}))
        assert not RunRepair.can_auto_execute(inputs, dict(active, **other.context))
        inputs.params["target"] = "browser"
        assert not RunRepair.can_auto_execute(inputs, active)
        inputs.params["target"] = "desktop"
        with monkeypatch.context() as scoped:
            _check_admin_dispatch(actor, full, inputs.params, scoped)
    assert service.invoke("computer_status", {}, actor.context)["enabled"]
    from app.application.computer_use import invoke_computer_use

    with monkeypatch.context() as scoped:
        scoped.setattr(ComputerUseService, "invoke", lambda *_: {
            "snapshot_id": "local", "data_url": "pixels", "recovery": {"data_url": "pixels"},
        })
        assert invoke_computer_use("computer_observe", {}, actor.context) == {
            "snapshot_id": "local", "recovery": {},
        }
    from app.fastapi_routes.tools_execute import run_tools_execute_agent

    receipt, status = run_tools_execute_agent(
        request=actor.request,
        body={"tool_id": "desktop_automation", "action": "computer_status", "params": {}},
        route_path="/api/tools/execute",
    )
    assert status == 200, receipt
    assert receipt["enabled"] and receipt["desktop_mode"]
    assert ("desktop_automation", "computer_observe") in authorized_tool_specs(actor.context)
    assert ("desktop_automation", "computer_observe") not in authorized_tool_specs(other.context)
    if role == "user":
        assert ("desktop_automation", "computer_execute") in authorized_tool_specs(actor.context)
        assert ("desktop_automation", "open_app") not in authorized_tool_specs(actor.context)
        from app.domain.shared_services import kellai_binding_store as wallet

        monkeypatch.setattr(wallet, "_store_path", lambda: tmp_path / "binding.json")
        scope, site = ("9", "7", "41"), "https://www.douyin.com"
        peer = "test_profile_1234"
        wallet.save_browser_account(scope, site, "service", owner_profile=peer, owner_number="owner")
        assert service.invoke("computer_status", {}, actor.context)["kellai"] == {
            "sites": [site], "login": "browser"
        }
        assert not wallet.browser_accounts(("9", "7", "42"))
        assert wallet.browser_accounts(scope, (peer, "owner"))["role"] == "本人账号"
        assert wallet.browser_accounts(scope, ("self", "service"))["role"] == "接待账号"
        assert wallet.browser_accounts(scope, ("other", "owner"))["role"] == "未匹配"
        assert wallet.browser_accounts(scope, (peer, "other"))["role"] == "未匹配"
        assert not wallet.connection_credentials()
        with pytest.raises(ValueError):
            wallet.save_browser_account(scope, site + "/?key=unsafe", "service")
        wallet.save_browser_account(scope, site, None)
        assert not wallet.browser_accounts(scope)
    assert not service.invoke("computer_status", {}, other.context)["success"]
    assert not service.invoke("computer_execute", {"target": "browser"}, actor.context)["success"]
    current["effective_autonomy_level"] = platform.return_value = 3
    assert not desktop_control(DesktopConsent(action="state"), actor.request)["active"]
    assert not desktop_control(DesktopConsent(action="stop"), actor.request)["active"]
    if role == "user":
        assert not RunRepair.can_auto_execute(inputs, active)
    assert not RunRepair.can_auto_execute(observe, full)
    assert not service.invoke("computer_status", {}, actor.context)["success"]
    current["effective_autonomy_level"] = platform.return_value = 4
    with pytest.raises(HTTPException):
        desktop_control(allow, actor.request)
    monkeypatch.setenv("XCAGI_COMPUTER_USE_ENABLED", "0")
    with pytest.raises(HTTPException):
        desktop_control(DesktopConsent(action="prepare"), actor.request)


def _check_admin_dispatch(actor, full, params, monkeypatch):
    """Dispatch through the SQL ledger and real approval policy, simulating only the device."""
    from types import SimpleNamespace

    from app.application.agent_orchestrator import run_repository
    from app.application.agent_orchestrator.orchestrator import AgentOrchestrator
    from app.application.agent_orchestrator.run_models import AgentRun
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_orchestrator.tool_executor import AgentToolExecutor
    from app.infrastructure.xiaox.binding import XiaoxBindingStore
    from app.infrastructure.xiaox.tools import XiaoxToolBridge
    from tests.test_application.test_xiaox_tools import _bind_goal, _invoke

    repo = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
    monkeypatch.setattr(run_repository, "get_agent_run_repository", lambda: repo)
    parent = AgentRun(user_id=str(actor.user_id), message="操作前台窗口", status="running")
    parent.metadata.update(runtime_context=full, runtime_execution_mode="execute")
    from app.application.agent_runtime.task_complexity import (
        initialize_complexity,
        observed_desktop_batch,
        recognition_instructions,
    )

    _bind_goal(parent)
    initialize_complexity(parent)
    assert "computer_observe" in recognition_instructions(parent)
    repo.save(parent)
    store = XiaoxBindingStore(repo)
    grant = store.create(parent.run_id)
    agent = AgentOrchestrator(
        repository=repo, tool_executor=SimpleNamespace(execute=AgentToolExecutor().execute)
    )
    from tests.test_computer_use_service import Adapter

    adapter = Adapter()
    image = adapter.observe()
    image["native_controls"] = {"window_handle": 7, "process_id": 8, "truncated": False, "controls": []}
    button = {"name": "返回", "automation_id": "btn", "control_type": "Button", "enabled": True}
    after = dict(image, grounding={"status": "candidate", "source": "ax", "candidates": [button]},
                 native_controls=dict(image["native_controls"], controls=[button]))
    adapter.result.update(steps_completed=2, success=False, verified=False, status="needs_verification")
    frames = iter([{"success": False, "status": "failed", "code": "stale_observation",
                    "executed": False, "message": "窗口变化"}, image, after, after])
    monkeypatch.setattr(adapter, "observe", lambda **_: next(frames))
    monkeypatch.setattr(ComputerUseService, "_desktop", staticmethod(lambda: adapter))
    bridge = XiaoxToolBridge(store, agent)
    assert not observed_desktop_batch(store.get(parent.run_id), params)
    tools = bridge.list_tool_definitions(grant.mcp_token)
    assert "computer_observe" in next(t.description for t in tools if t.name == "execute_action")
    result = bridge.invoke(grant.mcp_token, "capability_search", {"query": "抖音 关注 用户 私信"})
    assert "computer_observe" in result["next_step"]
    missing = bridge.invoke(grant.mcp_token, "execute_action", {
        "tool_id": "desktop_automation", "action": "computer_execute",
        "params": {key: value for key, value in params.items() if key != "snapshot_id"},
    })
    assert missing.get("error_code") == "desktop_observation_required", missing
    assert not store.get(parent.run_id).metadata.get("calls")
    read = {"tool_id": "desktop_automation", "action": "computer_observe", "params": {}}
    assert bridge.invoke(grant.mcp_token, "execute_read", read)["status"] == "failed"
    observed = bridge.invoke(grant.mcp_token, "execute_read", read)
    assert observed["tool_calls"][0]["params"]["include_controls"] is True
    assert not observed_desktop_batch(store.get(parent.run_id), params)
    params = dict(params, snapshot_id=observed["tool_calls"][0]["output"]["snapshot_id"])
    del params["request_id"]
    params["verification"] = {"new_button": "返回"}
    params["steps"] = [{"action": "press", "keys": "Command+L"}, {"action": "press", "keys": "enter"}]
    submitted = _invoke(bridge, grant.mcp_token, "execute_action", {
        "call_id": "input", "tool_id": "desktop_automation", "action": "computer_execute", "params": params,
    })
    calls = repo.get(parent.run_id).metadata["xiaox_runtime"]["calls"]
    assert len(calls) == 3
    from app.domain.autonomy.computer_use_policy import desktop_progress

    assert "new_button" in observed["next_step"]
    assert "重新观察" in submitted["next_step"]
    assert desktop_progress(observed)
    assert desktop_progress(calls["input"]["receipt"])
    assert not calls["input"]["receipt"]["business_effect_verified"]
    refreshed = bridge.invoke(grant.mcp_token, "execute_read", read)
    assert refreshed["tool_calls"][0]["output"]["snapshot_id"] != params["snapshot_id"]
    assert not observed_desktop_batch(store.get(parent.run_id), params)
    child = repo.get(next(c["child_run_id"] for c in calls.values() if c["action"] == "computer_execute"))
    assert any(event.event_type == "step.auto_approved" for event in child.events), child.status
    assert child.steps[0].params["request_id"] == params["snapshot_id"]
    assert child.steps[0].output["executed"] is True, child.steps[0].output
    assert [steps for steps, _ in adapter.calls] == [[
        {"action": "press", "keys": ["command", "l"]}, {"action": "press", "keys": ["enter"]},
    ]]

def test_button_readback_never_crosses_windows_or_retries_input():
    from types import SimpleNamespace

    from app.desktop_automation.control_grounding import read_new_button

    button = {"name": "打开", "automation_id": "id", "control_type": "Button", "enabled": True}
    frame = {"success": True, "grounding": {"status": "candidate", "source": "ax", "candidates": [button]},
             "native_controls": {"truncated": False, "window_handle": 12, "process_id": 7}}
    adapter = SimpleNamespace(observe=lambda **kwargs: frame)
    result = dict(status="needs_verification", executed=True, steps_completed=1, verified=False, success=False)
    expected = dict(window_handle=11, process_id=7)
    assert not read_new_button(adapter, result, expected, "打开", 1, lambda: False)["verified"]
    expected["window_handle"] = 12
    assert not read_new_button(adapter, result, expected, "打开", 1, lambda: True)["verified"]
    assert not read_new_button(adapter, result, expected, "打开", 2, lambda: False)["verified"]
    assert read_new_button(adapter, result, expected, "打开", 1, lambda: False)["verified"]
