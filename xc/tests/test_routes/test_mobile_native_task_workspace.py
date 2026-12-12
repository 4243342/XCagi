import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.application.agent_orchestrator import (
    InMemoryAgentRunRepository,
    set_agent_run_repository_for_tests,
)
from app.application.agent_orchestrator.run_models import AgentRun, AgentStep, ToolCall
from app.application.agent_orchestrator.task_background import apply_approved_step
from app.application.agent_orchestrator.task_context import apply_task_context
from app.application.agent_orchestrator.task_execution_repository import (
    InMemoryTaskExecutionRepository,
    set_task_execution_repository_for_tests,
)
from app.application.agent_orchestrator.task_models import AgentTask
from app.fastapi_routes.mobile_extensions import backends
from app.fastapi_routes.mobile_extensions.routes_tasks import TaskRoutes, task_summary
from app.infrastructure.auth.agent_principal import AgentPrincipal, require_agent_principal


@pytest.fixture
def native():
    repo = InMemoryAgentRunRepository()
    set_agent_run_repository_for_tests(repo)
    set_task_execution_repository_for_tests(InMemoryTaskExecutionRepository())
    from app.fastapi_routes.domains.agent.agent_routes import router as desktop_agent_router

    app = FastAPI()
    app.include_router(desktop_agent_router)
    app.include_router(
        TaskRoutes(backends.task_reader, lambda: None).router, prefix="/api/mobile/v1"
    )
    app.dependency_overrides[require_agent_principal] = lambda: AgentPrincipal(
        user_id="owner", tenant_id="tenant"
    )
    yield TestClient(app), repo
    set_task_execution_repository_for_tests(None)
    set_agent_run_repository_for_tests(None)


def test_mobile_reads_the_original_desktop_task_and_later_execution_receipt(native):
    client, repo = native
    step = AgentStep(
        "update_inventory",
        "business_db",
        "write",
        params={"entity": "products", "operation": "upsert", "payload": {"model": "SKU-1"}},
        risk="medium",
        status="waiting_user",
    )
    original = AgentRun(
        user_id="owner",
        message="跨端库存任务",
        status="waiting_user",
        steps=[step],
        metadata={
            "runtime_context": {
                "tenant_id": "tenant",
                "task_id": "shared-task",
                "conversation_id": "shared-conversation",
            }
        },
    )
    apply_task_context(original, original.metadata["runtime_context"])
    original.add_event(
        "step.waiting_user",
        data={
            "step_id": step.step_id,
            "tool_id": step.tool_id,
            "action": step.action,
            "risk": step.risk,
            "idempotent": step.idempotent,
        },
    )
    repo.save(original)
    waiting = client.get("/api/mobile/v1/workspace/agent/tasks/shared-task")
    assert waiting.status_code == 200
    before = waiting.json()["data"]
    assert before["task_id"] == "shared-task"
    assert before["conversation_id"] == "shared-conversation"
    assert before["status"] == "waiting_user"
    assert before["approval_required"] is True
    assert before["approval_status"] == "pending"
    assert before["attention_state"] == "approval_required"
    assert before["active_run_id"] == before["active_run"]["run_id"] == original.run_id

    # The original runtime changes state, then both client surfaces read the
    # same persisted identity and result. No mobile task mirror is created.
    apply_approved_step(original, step, approved_by="owner")
    repo.save(original)
    step.status = original.status = "running"
    repo.save(original)
    receipt = {"success": True, "execution_status": "committed", "receipt_id": "inventory-1"}
    step.status = original.status = "completed"
    step.output = dict(receipt)
    original.tool_calls.append(
        ToolCall(
            step.step_id,
            step.node_id,
            step.tool_id,
            step.action,
            params=dict(step.params),
            status="completed",
            output=dict(receipt),
        )
    )
    repo.save(original)
    completed = client.get("/api/mobile/v1/workspace/agent/tasks/shared-task")
    assert completed.status_code == 200
    after = completed.json()["data"]
    assert after["task_id"] == before["task_id"]
    assert after["conversation_id"] == before["conversation_id"]
    assert after["status"] == "completed"
    assert after["attention_state"] == "result_unread"
    assert after["active_run_id"] == before["active_run_id"]
    assert after["execution_status"] == "completed"
    assert after["approval_status"] == "approved"
    assert after["approval_required"] is False
    assert after["active_run"]["tool_calls"][0]["output"] == receipt
    assert after["active_run"]["tool_calls"][0]["call_id"] == original.tool_calls[0].call_id
    assert len(repo.list_tasks(user_id="owner", tenant_id="tenant")) == 1


@pytest.mark.parametrize("attention", ["", "approval_required"])
def test_mobile_does_not_infer_approval_from_a_legacy_waiting_task(native, attention):
    client, repo = native
    task = AgentTask(
        task_id="legacy-wait",
        user_id="owner",
        tenant_id="tenant",
        title="旧等待任务",
        status="waiting_user",
        attention_state=attention,
    )
    repo._tasks[(task.tenant_id, task.user_id, task.task_id)] = task
    response = client.get("/api/mobile/v1/workspace/agent/tasks/legacy-wait")
    assert response.status_code == 200
    payload = response.json()["data"]
    assert payload["status"] == "waiting_user"
    assert payload["approval_status"] == "unknown"
    assert payload["approval_required"] is False
    assert payload["attention_state"] == ""
    assert payload["capabilities"].get("approve", False) is False


def test_mobile_summary_projects_original_attempt_and_run_identity():
    original = AgentTask(
        task_id="task-1",
        user_id="owner",
        tenant_id="tenant",
        title="同一任务",
        conversation_id="conversation-1",
        active_run_id="run-2",
        attempt=2,
    )
    summary = task_summary(original)
    for key in ("task_id", "conversation_id", "active_run_id", "attempt", "updated_at", "status"):
        assert summary[key] == original.to_dict()[key]


@pytest.mark.parametrize("suffix", ["", "/read", "/archive"])
def test_native_task_preserves_desktop_tenant_boundary(native, suffix):
    client, repo = native
    task = AgentTask(task_id="private", user_id="owner", tenant_id="other", title="private")
    repo._tasks[(task.tenant_id, task.user_id, task.task_id)] = task
    before = task.to_dict()
    response = client.request(
        "POST" if suffix else "GET", f"/api/mobile/v1/workspace/agent/tasks/private{suffix}"
    )
    assert response.status_code == 404
    assert repo.get_task(user_id="owner", tenant_id="other", task_id="private").to_dict() == before


@pytest.mark.parametrize("action", ["pause", "resume", "cancel", "retry", "continue"])
def test_native_run_cannot_control_another_mod(native, action):
    client, repo = native
    run = AgentRun(
        user_id="owner",
        message="private",
        status="running",
        metadata={
            "runtime_context": {
                "tenant_id": "tenant",
                "_mod_authorization": {"mod_id": "private-mod"},
            }
        },
    )
    repo.save(run)
    before = run.to_dict()
    response = client.post(f"/api/mobile/v1/workspace/agent/runs/{run.run_id}/{action}", json={})
    assert response.status_code in {403, 404}
    assert repo.get(run.run_id).to_dict() == before


def test_native_task_surface_keeps_original_auth_dependency(native):
    client, _ = native
    client.app.dependency_overrides.clear()
    response = client.get("/api/mobile/v1/workspace/agent/tasks/private")
    assert response.status_code == 401
    assert client.post("/api/mobile/v1/workspace/agent/runs", json={}).status_code == 404


@pytest.mark.parametrize("prefix", ["/api/agent", "/api/mobile/v1/workspace/agent"])
def test_passive_task_surface_reads_original_and_rejects_mutations(native, monkeypatch, prefix):
    client, repo = native
    task = AgentTask(
        task_id="host-original",
        user_id="owner",
        tenant_id="tenant",
        title="review",
        status="completed",
    )
    repo._tasks[(task.tenant_id, task.user_id, task.task_id)] = task
    before = task.to_dict()
    monkeypatch.setenv("XCAGI_PASSIVE_NODE", "1")
    endpoint = f"{prefix}/tasks/{task.task_id}"
    assert client.get(endpoint).status_code == 200
    for path in (f"{endpoint}/archive", f"{prefix}/runs/host-run/retry"):
        denied = client.post(path, json={})
        assert denied.status_code == 503
        assert "desktop_host_required" in str(denied.json()["detail"])
    assert (
        repo.get_task(user_id="owner", tenant_id="tenant", task_id=task.task_id).to_dict() == before
    )
    monkeypatch.setenv("XCAGI_PASSIVE_NODE", "0")
    assert client.post(f"{endpoint}/archive").status_code == 200
    assert repo.get_task(user_id="owner", tenant_id="tenant", task_id=task.task_id).archived_at


def test_native_context_capacity_is_the_same_scoped_read_on_both_clients(native):
    client, repo = native
    run = AgentRun(
        user_id="owner",
        message="context",
        metadata={
            "runtime_type": "xiaox",
            "runtime_context": {"tenant_id": "tenant", "task_id": "context-task"},
            "xiaox_runtime": {
                "model_requests": {
                    "original": {
                        "started_at": 1,
                        "state": "completed",
                        "attempt": 1,
                        "route_identity": "a" * 64,
                        "model_identity_verified": True,
                        "gateway_kind": "responses",
                        "_context_window": 12000,
                        "_context_input_kind": "text",
                        "_context_input_receipt": {
                            "basis": "responses.usage.input_tokens",
                            "count": 1234,
                            "observed_at": 2,
                        },
                        "usage": {
                            "prompt_tokens": 1234,
                            "completion_tokens": 6,
                            "total_tokens": 1240,
                        },
                    }
                }
            },
        },
    )
    apply_task_context(run, run.metadata["runtime_context"])
    repo.save(run)
    endpoints = [
        f"{prefix}/tasks/context-task"
        for prefix in ("/api/agent", "/api/mobile/v1/workspace/agent")
    ]
    first, second = [
        client.get(path).json()["data"]["active_run"]["context_capacity"] for path in endpoints
    ]
    assert first == second and first["recent_input"] == 1234 and first["current_remaining"] is None
    assert first["scope"] == "last_execution_request" and first["unit"] == "tokens"
    assert first["route_identity"] == "a" * 64 and first["status"] == "observed"
    assert first["usage_basis"] == "responses.usage.input_tokens"
    assert first["recent_input_ratio"] == round(1234 / 12000, 6)
    assert len(repo.get(run.run_id).llm_calls) == 0
    for principal in (
        AgentPrincipal(user_id="other", tenant_id="tenant"),
        AgentPrincipal(user_id="owner", tenant_id="other"),
    ):
        client.app.dependency_overrides[require_agent_principal] = lambda: principal
        for path in endpoints:
            denied = client.get(path)
            assert denied.status_code in {403, 404} and "1234" not in denied.text
    client.app.dependency_overrides.pop(require_agent_principal)
    assert all(client.get(path).status_code == 401 for path in endpoints)
