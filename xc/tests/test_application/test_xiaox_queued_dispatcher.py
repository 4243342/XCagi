"""Host-side autonomous dispatch regression; external model I/O is synthetic."""

from __future__ import annotations

import time

import httpx

from app.application.agent_orchestrator.task_dispatcher import (
    AgentTaskDispatcher,
    set_agent_task_dispatcher_for_tests,
)
from app.application.super_employee.para import ParaClient
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_http_runtime import runtime_entry as runtime_entry


def test_dispatcher_claims_persisted_local_task_without_para(runtime_entry, monkeypatch):
    """The real host polling loop must not need an available Para transport."""
    state = runtime_entry
    para_attempts = []

    def offline(*args, **kwargs):
        para_attempts.append("transport")
        raise httpx.ConnectError("isolated Para transport is offline")

    monkeypatch.setattr(ParaClient, "para_api_url", lambda self: "http://127.0.0.1:1")
    monkeypatch.setattr(ParaClient, "para_token", offline)
    monkeypatch.setattr(ParaClient, "para_request", offline)
    dispatcher = AgentTaskDispatcher(
        execution_repository=state.queue,
        run_repository=state.repository,
        max_workers=1,
        poll_seconds=0.1,
        lease_seconds=120,
    )
    set_agent_task_dispatcher_for_tests(dispatcher)
    payload = {"message": "解释库存含义", "request_id": "local-with-para-offline"}
    admitted = state.client.post("/api/agent/runs", json=payload)
    assert admitted.status_code == 202, admitted.text
    run_id = admitted.json()["data"]["run_id"]
    original = state.repository.get(run_id)
    task_id = original.metadata["task_context"]["task_id"]
    assert state.queue.get(run_id).execution_count == 0
    assert state.calls == []

    # No manual claim or drain: the coordinator reads the persisted row.
    dispatcher.start()
    try:
        deadline = time.monotonic() + state.settings.turn_timeout_seconds + 15
        while time.monotonic() < deadline:
            execution = state.queue.get(run_id)
            if execution.state in {"succeeded", "failed", "unknown", "cancelled"}:
                break
            time.sleep(0.1)
        assert state.queue.get(run_id).state == "succeeded"
        saved = state.repository.get(run_id)
        assert saved.status == "completed"
        assert saved.metadata["task_context"]["task_id"] == task_id
        assert saved.user_id == original.user_id
        assert state.queue.get(run_id).execution_count == 1
        assert len(state.calls) == 1
        assert state.calls[0]["run_id"] == run_id
        assert para_attempts == []
    finally:
        dispatcher.stop(timeout=15)


def test_restart_after_queue_write_outage_reuses_returned_xiaox_receipt(runtime_entry, monkeypatch):
    state = runtime_entry
    admitted = state.client.post(
        "/api/agent/runs", json={"message": "解释库存含义", "request_id": "settlement-outage"}
    )
    assert admitted.status_code == 202, admitted.text
    run_id = admitted.json()["data"]["run_id"]
    claim = state.queue.claim("first", lease_seconds=120, run_id=run_id)
    first = AgentTaskDispatcher(execution_repository=state.queue, run_repository=state.repository)

    def offline(*args, **kwargs):
        raise TimeoutError("queue write unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(state.queue, "finish", offline)
        first._execute_claim(claim, "first")
    assert state.repository.get(run_id).status == "completed"
    assert state.queue.get(run_id).state == "running"
    assert len(state.calls) == 1

    restarted = AgentTaskDispatcher(execution_repository=state.queue, run_repository=state.repository)
    recovered = state.queue.claim(
        "second", lease_seconds=120, run_id=run_id, now=claim.lease_expires_at
    )
    assert recovered.recovery_count == 1
    restarted._execute_claim(recovered, "second")
    assert state.queue.get(run_id).state == "succeeded"
    assert state.repository.get(run_id).status == "completed"
    assert len(state.calls) == 1


def test_chat_completes_behind_expired_unreadable_effect(runtime_entry):
    from app.db.models.agent import AgentTaskExecutionRecord
    from app.db.models.task_lifecycle import TaskLifecycleRecord

    state = runtime_entry

    def admit(message, request_id):
        response = state.client.post(
            "/api/agent/runs", json={"message": message, "request_id": request_id}
        )
        assert response.status_code == 202, response.text
        return response.json()["data"]["run_id"]

    old = admit("旧任务", "old-effect")
    claim = state.queue.claim("old-worker", run_id=old, lease_seconds=120)
    key = ("agent", claim.tenant_id, old)
    damaged = '{"history":[],"effects":["pending-write",{}]}'
    with state.actor.factory.begin() as db:
        row = db.get(AgentTaskExecutionRecord, old)
        row.lease_expires_at = claim.heartbeat_at
        row.priority = 0
        db.get(TaskLifecycleRecord, key).body_json = damaged
    fresh = admit("你好", "fresh-chat")
    dispatcher = AgentTaskDispatcher(
        execution_repository=state.queue,
        run_repository=state.repository,
        max_workers=1,
        poll_seconds=0.1,
        lease_seconds=120,
    )
    set_agent_task_dispatcher_for_tests(dispatcher)
    dispatcher.start()
    try:
        admitted_by = time.monotonic() + 15
        deadline = admitted_by + state.settings.turn_timeout_seconds
        while time.monotonic() < deadline:
            status = state.queue.get(fresh).state
            if status == "queued" and time.monotonic() >= admitted_by:
                raise AssertionError("chat still waiting behind the unreadable receipt")
            if status not in {"queued", "running", "claimed"}:
                break
            time.sleep(0.1)
        assert state.queue.get(fresh).state == "succeeded"
        assert state.repository.get(fresh).status == "completed"
        assert [call["run_id"] for call in state.calls] == [fresh]
        assert state.queue.get(old).execution_count == 1
        assert state.queue.get(old).recovery_count == 0
        with state.actor.factory() as db:
            assert db.get(TaskLifecycleRecord, key).body_json == damaged
    finally:
        dispatcher.stop(timeout=15)
