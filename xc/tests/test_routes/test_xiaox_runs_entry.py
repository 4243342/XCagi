"""Natural-language HTTP tasks share the durable fixed-executor entry."""

from dataclasses import replace

import pytest

from app.application.agent_runtime import gateway
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_http_runtime import runtime_entry as runtime_entry


def test_create_get_and_list_xiaox_parent_with_host_goal_admission(runtime_entry):
    state = runtime_entry
    response = state.client.post(
        "/api/agent/runs",
        json={
            "message": "解释库存含义",
            "request_id": "explain-one",
            "user_id": "forged-user",
            "system_prompt": "untrusted instructions",
            "expected_operations": [{"tool_id": "forged"}],
            "runtime_context": {
                "user_id": "forged-user",
                "tenant_id": "forged-tenant",
                "_actor_authorization": {"proof": "forged"},
                "runtime_expected_operations": [{"tool_id": "forged"}],
                "source": "route-test",
            },
        },
    )
    assert response.status_code == 202, response.text
    payload = response.json()
    assert payload["data"]["status"] == "queued"
    assert payload["execution"]["state"] == "queued"
    assert state.calls == state.servers == []
    parent = state.drain(payload["data"]["run_id"])
    assert parent.intent == "xiaox.runtime" and parent.status == "completed"
    assert parent.user_id == str(state.actor.user_id)
    context = parent.metadata["runtime_context"]
    assert context["tenant_id"] == str(state.actor.tenant_id)
    assert context["_actor_authorization"] == state.actor.context["_actor_authorization"]
    assert context["source"] == "xiaox_runtime"
    assert "runtime_expected_operations" not in parent.metadata
    assert "runtime_expected_operations" not in context
    assert "untrusted instructions" not in parent.metadata["_xiaox_system_prompt"]
    assert state.calls[0]["completion_mode"] == "auto"
    assert "admit_goal" not in state.calls[0]
    assert state.queue.get(parent.run_id).state == "succeeded"
    assert parent.steps == [] and parent.tool_calls == []
    assert "_actor_authorization" not in response.text
    assert (
        state.client.get(f"/api/agent/runs/{parent.run_id}").json()["data"]["run_id"]
        == parent.run_id
    )
    listing = state.client.get("/api/agent/runs").json()
    assert [run["run_id"] for run in listing["data"]] == [parent.run_id]


@pytest.mark.parametrize("level", [1, 2])
def test_agent_run_freezes_authenticated_tenant_level(runtime_entry, trusted_actor, level):
    from app.application.tenant_workspace_prefs import ENTERPRISE_LEVEL_KEY, patch_workspace_prefs
    from app.db.models.tenant import Tenant

    actor = trusted_actor(tenant_id=42)
    with actor.factory.begin() as db:
        db.add(Tenant(id=42, code="direct-agent", owner_user_id=actor.user_id))
    patch_workspace_prefs(
        "tenant:42", {ENTERPRISE_LEVEL_KEY: level}, enterprise_actor_id=actor.user_id
    )
    response = runtime_entry.client.post(
        "/api/agent/runs",
        headers=actor.headers,
        json={
            "message": "解释库存含义",
            "auto_execute": False,
            "runtime_context": {"tenant_id": "99", "execution_autonomy_level": 6},
        },
    )
    assert response.status_code == 200, response.text
    parent = runtime_entry.repository.get(response.json()["data"]["run_id"])
    assert parent.metadata["runtime_context"]["execution_autonomy_level"] == level
    assert parent.metadata["runtime_context"]["tenant_id"] == "42"
    assert runtime_entry.calls == runtime_entry.servers == []


def test_auto_execute_false_persists_without_io_and_resumes_same_parent(runtime_entry):
    state = runtime_entry
    body = {"message": "解释库存含义", "auto_execute": False, "request_id": "stage-one"}
    response = state.client.post("/api/agent/runs", json=body)
    assert response.status_code == 200, response.text
    payload = response.json()
    run_id = payload["data"]["run_id"]
    assert payload["data"]["status"] == "paused"
    assert payload["runtime_result"]["resume_required"] is True
    assert payload["capabilities"]["resume"] is True
    parent = state.repository.get(run_id)
    assert parent.metadata["xiaox_runtime"]["generation"] == 0
    assert parent.metadata["xiaox_runtime"]["token_hashes"] == {}
    assert parent.metadata["xiaox_runtime"]["calls"] == {}
    assert state.calls == state.servers == []
    duplicate = state.client.post("/api/agent/runs", json=body)
    assert duplicate.json()["data"]["run_id"] == run_id
    assert duplicate.json()["runtime_result"]["deduplicated"] is True
    conflict = state.client.post("/api/agent/runs", json={**body, "auto_execute": True})
    assert conflict.status_code == 409
    assert state.calls == state.servers == []

    resumed = state.client.post(
        f"/api/agent/runs/{run_id}/resume", json={"request_id": "resume-one"}
    )
    assert resumed.status_code == 202, resumed.text
    assert resumed.json()["data"]["run_id"] == run_id
    assert resumed.json()["data"]["status"] == "queued"
    assert state.calls == state.servers == []
    assert state.drain(run_id).status == "completed"
    assert len(state.calls) == len(state.servers) == 1
    assert state.calls[0]["completion_mode"] == "auto" and "admit_goal" not in state.calls[0]
    assert state.repository.get(run_id).metadata["xiaox_runtime"]["generation"] == 1
    assert len(state.repository.list_recent()) == 1


def test_onboarding_conversation_reference_gets_host_revision(runtime_entry):
    state = runtime_entry
    response = state.client.post(
        "/api/agent/runs",
        json={
            "message": "解释库存含义",
            "runtime_context": {
                "conversation_id": "onboarding-conversation",
                "_conversation_revision": 999,
                "source": "product_onboarding_first_order",
            },
        },
    )
    assert response.status_code == 202, response.text
    run_id = response.json()["data"]["run_id"]
    parent = state.repository.get(run_id)
    assert parent.metadata["runtime_context"]["_conversation_revision"] == 0
    assert state.calls == state.servers == []
    assert state.drain(run_id).status == "completed"


def test_run_cannot_bind_another_owners_conversation(runtime_entry, trusted_actor):
    from app.application.task_conversation_store import task_conversation_store

    state = runtime_entry
    other = trusted_actor(role="user")
    task_conversation_store.prepare_revision(session_id="private-history", user_id=other.user_id)
    response = state.client.post(
        "/api/agent/runs",
        json={"message": "解释库存含义", "runtime_context": {"conversation_id": "private-history"}},
    )
    assert response.status_code == 403, response.text
    assert state.repository.list_recent() == []
    assert state.calls == state.servers == []


def test_conversation_deleted_before_worker_blocks_queued_run(runtime_entry):
    from app.application.task_conversation_store import task_conversation_store

    state = runtime_entry
    response = state.client.post(
        "/api/agent/runs",
        json={"message": "解释库存含义", "runtime_context": {"conversation_id": "deleted-history"}},
    )
    assert response.status_code == 202, response.text
    run_id = response.json()["data"]["run_id"]
    assert task_conversation_store.delete_session(
        session_id="deleted-history", user_id=state.actor.user_id
    )
    blocked = state.drain(run_id)
    assert blocked.status in {"blocked", "failed"}
    assert state.calls == state.servers == []


def test_cancel_staged_parent_never_creates_runtime_authority(runtime_entry):
    state = runtime_entry
    created = state.client.post(
        "/api/agent/runs", json={"message": "解释库存含义", "auto_execute": False}
    ).json()["data"]
    run_id = created["run_id"]
    cancelled = state.client.post(f"/api/agent/runs/{run_id}/cancel")
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["data"]["status"] == "cancelled"
    assert state.client.post(f"/api/agent/runs/{run_id}/resume", json={}).status_code == 409
    assert state.repository.get(run_id).metadata["xiaox_runtime"]["generation"] == 0
    assert state.calls == state.servers == []


def test_unqualified_entry_queues_but_worker_blocks_without_a_native_fallback(runtime_entry):
    state = runtime_entry
    state.settings = replace(state.settings, qualification_file=None)
    response = state.client.post("/api/agent/runs", json={"message": "解释库存含义"})
    # HTTP only enqueues a durable parent; qualification is enforced by the worker.
    assert response.status_code == 202, response.text
    payload = response.json()
    assert payload["data"]["status"] == "queued"
    assert payload["runtime_result"]["legacy_fallback_allowed"] is False
    assert state.calls == state.servers == []

    run_id = payload["data"]["run_id"]
    blocked = state.drain(run_id)
    result = blocked.final_output["xiaox_result"]
    assert result["run_id"] == run_id and result["ok"] is False
    assert result["error_code"] == "runtime_policy_blocked"
    assert result["legacy_fallback_allowed"] is False
    assert blocked.metadata["xiaox_runtime"]["generation"] == 0
    assert state.queue.get(run_id).last_error_code == "runtime_policy_blocked"
    assert state.repository.get(run_id).final_output["xiaox_result"]["run_id"] == run_id
    assert len(state.repository.list_recent()) == 1
    assert state.calls == state.servers == []


@pytest.mark.parametrize(
    "override",
    [
        {"auto_execute": "false"},
        {"auto_execute": 0},
        {"request_id": ""},
        {"request_id": []},
        {"runtime_context": None},
    ],
)
def test_invalid_admission_fields_do_not_create_a_task(runtime_entry, override):
    state = runtime_entry
    response = state.client.post("/api/agent/runs", json={"message": "解释库存含义", **override})
    assert response.status_code == 400
    assert state.repository.list_recent() == []
    assert state.calls == state.servers == []


def test_explicit_tool_task_keeps_controlled_graph_lane(runtime_entry, monkeypatch):
    state = runtime_entry
    monkeypatch.setattr(
        gateway, "run_runtime_task", lambda **kw: pytest.fail("explicit leaf recursed into Xiaox")
    )
    response = state.client.post(
        "/api/agent/tasks",
        json={
            "task_id": "explicit-query",
            "title": "查询产品",
            "tool_id": "products",
            "action": "query",
            "params": {"keyword": "XG-5003"},
        },
    )
    assert response.status_code == 202, response.text
    run = state.repository.get(response.json()["data"]["run_id"])
    assert run.metadata.get("runtime_type") != "xiaox"
    assert (run.steps[0].tool_id, run.steps[0].action) == ("products", "query")
    assert state.calls == state.servers == []


def test_host_change_blocks_original_queue_with_actionable_chat_and_progress(runtime_entry, monkeypatch):
    from app.application.agent_orchestrator.task_progress import task_progress_snapshot
    from app.application.agent_runtime.chat import runtime_chat_payload
    from app.infrastructure.xiaox import policy

    state = runtime_entry
    response = state.client.post("/api/agent/runs", json={"message": "解释库存含义"})
    assert response.status_code == 202
    run_id = response.json()["data"]["run_id"]
    changed = {**policy.qualification_host_identity(), "git_sha": "a" * 40}
    monkeypatch.setattr(policy, "qualification_host_identity", lambda: changed)
    state.drain(run_id)
    blocked = state.repository.get(run_id)
    result = blocked.final_output["xiaox_result"]
    assert result["error_code"] == "runtime_policy_blocked"
    assert result["execution_state"] == blocked.status == "blocked"
    assert result.get("failure_stage") == "runtime_setup"
    progress = task_progress_snapshot(blocked)
    assert progress["detail"] == runtime_chat_payload(result)["response"]
    assert "模型设置" in progress["detail"] and "运行验收" in progress["detail"]
    assert "Exact route" not in str(result)
    tasks = state.client.get("/api/agent/tasks").json()["data"]
    current = next(task for task in tasks if task["active_run_id"] == run_id)
    assert current["progress"]["detail"] == progress["detail"]
    assert state.calls == state.servers == []
    assert state.queue.get(run_id).execution_count == 1


def test_setup_retry_keeps_original_run_and_control_receipt_when_double_clicked(runtime_entry):
    state = runtime_entry
    settings = state.settings
    state.settings = replace(settings, qualification_file=None)
    created = state.client.post("/api/agent/runs", json={"message": "解释库存含义"})
    run_id = created.json()["data"]["run_id"]
    blocked = state.drain(run_id)
    assert blocked.status == "blocked" and not state.calls
    state.settings = settings
    endpoint = f"/api/agent/runs/{run_id}/retry"
    retried = state.client.post(endpoint)
    assert retried.status_code == 202, retried.text
    queued = state.repository.get(run_id)
    assert queued.status == state.queue.get(run_id).state == "queued"
    command = state.repository.latest_task_control(run_id)
    assert command.status == "applied"
    duplicate = state.client.post(endpoint)
    assert duplicate.status_code == 409, duplicate.text
    assert state.repository.latest_task_control(run_id).command_id == command.command_id
    assert state.repository.get(run_id).to_dict() == queued.to_dict()
    assert state.drain(run_id).status == "completed"
    assert len(state.calls) == 1 and state.calls[0]["run_id"] == run_id
    assert len(state.repository.list_recent()) == 1


@pytest.mark.parametrize("action", ["resume", "retry"])
def test_control_against_pending_queue_never_invents_a_resume(runtime_entry, action):
    state = runtime_entry
    created = state.client.post("/api/agent/runs", json={"message": "解释库存含义"})
    run_id = created.json()["data"]["run_id"]
    before = state.repository.get(run_id).to_dict()
    queue = state.queue.get(run_id).to_dict()
    refused = state.client.post(f"/api/agent/runs/{run_id}/{action}", json={})
    assert refused.status_code == 409
    assert refused.json()["runtime_result"]["error_code"] == "binding_conflict"
    assert state.repository.latest_task_control(run_id) is None
    assert state.repository.get(run_id).to_dict() == before
    assert state.queue.get(run_id).to_dict() == queue
    assert not state.calls


def test_late_resume_cannot_supersede_a_pending_pause_on_the_original_queue(runtime_entry):
    from app.application.agent_orchestrator.task_execution_models import ExecutionControlConflict

    state = runtime_entry
    created = state.client.post("/api/agent/runs", json={"message": "解释库存含义"})
    run_id = created.json()["data"]["run_id"]
    run = state.repository.get(run_id)
    pause = state.repository.request_task_control(run_id, "pause", requested_by=run.user_id)
    with pytest.raises(ExecutionControlConflict):
        state.repository.request_task_control(run_id, "resume", requested_by=run.user_id)
    assert state.repository.latest_task_control(run_id).to_dict() == pause.to_dict()
    assert state.repository.get(run_id).to_dict() == run.to_dict()
    assert state.queue.get(run_id).execution_count == 0
