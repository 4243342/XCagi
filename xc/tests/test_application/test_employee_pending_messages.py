"""The parent must not imply receipt or completion for an unresolved employee call."""

import asyncio

import pytest

from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_http_runtime import dynamic_chat_runtime as dynamic_chat_runtime
from tests.fixtures.xiaox_http_runtime import runtime_entry as runtime_entry
from tests.test_application.test_subtask_contract_group_dispatch import (
    _approve,
    _drain_original,
    _root,
)
from tests.test_application.test_subtask_contract_group_dispatch import native_group as native_group


@pytest.mark.parametrize(
    "state,expected",
    [
        ("blocked", "受阻"),
        ("unknown", "核对"),
        ("waiting_approval", "审批"),
        ("waiting_auth", "授权"),
        ("waiting_input", "补充"),
        ("paused", "暂停"),
        ("queued", "排队"),
        ("running", "执行中"),
        ("retrying", "重试"),
        ("pending", "尚未完成"),
        ("processing", "处理中"),
        ("planning", "计划"),
        ("accepted", "已接收"),
    ],
)
def test_employee_message_keeps_original_state_and_run(monkeypatch, state, expected):
    from app.application.employee_runtime import executor
    from app.domain.shared_services.tools_workflow_workspace import _registered_router_employee

    result = {
        "success": False,
        "execution_state": state,
        "agent_run_id": "original",
        "error": "private diagnostics",
    }
    monkeypatch.setattr(executor, "execute_employee_task_local", lambda *_a, **_kw: result)
    response = _registered_router_employee(
        "execute",
        {"employee_id": "group-reporter", "task": "核对"},
        {"employee_collaboration_run": True},
        "normal",
        "",
    )
    assert response["execution_state"] == state
    assert response["agent_run_id"] == "original"
    assert response["retryable"] is False
    assert expected in response["message"]
    assert ("已接收" in response["message"]) == (state == "accepted")
    assert "private diagnostics" not in response["message"]


def test_version_change_before_employee_start_explains_block_without_replay(
    native_group, monkeypatch
):
    from app.application.agent_runtime.runtime_error_surface import RUNTIME_SETUP_BLOCKED
    from app.infrastructure.xiaox import policy

    state = native_group
    identity = {"user_id": state.actor.user_id, "group_id": state.group["id"]}
    result = asyncio.run(
        state.service.post_message(**identity, text="查询群聊原客户的原始客户编号", dispatch=True)
    )
    order, parent = _root(state.repository, state.service, result)
    host = policy.qualification_host_identity()
    changed = {**host, "git_sha": "f" * 40 if host["git_sha"] != "f" * 40 else "e" * 40}
    monkeypatch.setattr(policy, "qualification_host_identity", lambda: changed)
    parent = _drain_original(state.repository, state.queue, parent.run_id)
    if parent.status == "waiting_user":
        parent = _approve(state.repository, parent, state.actor, state.actor.context)
    assert parent.status == "blocked"
    receipt = parent.tool_calls[-1].output
    assert receipt["execution_state"] == "blocked"
    assert receipt["retryable"] is False
    assert receipt["data"]["result"]["outputs"][0]["error_code"] == "runtime_policy_blocked"
    assert parent.error == receipt["message"] == RUNTIME_SETUP_BLOCKED
    for _ in range(2):
        history = state.service.get_messages(**identity)
        latest = [row for row in history if row.get("work_order_id") == order["work_order_id"]][-1]
        assert latest["kind"] == "work_progress"
        assert latest["payload"]["success"] is False
        assert "运行配置未通过检查" in latest["body"]
        assert "已接收" not in latest["body"]
    assert not state.transports and not state.model_requests
    assert [r.run_id for r in state.repository.list_recent()] == [parent.run_id]
