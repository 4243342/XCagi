"""Execution failures retain their original stage across SQL reloads."""

import json

import pytest

from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.domain.task_lifecycle.action_feedback import worker_failure
from app.domain.task_lifecycle.agent_runtime_results import (
    read_failure_message,
    terminal_read_failure,
)
from app.infrastructure.xiaox.binding import XiaoxBindingStore
from app.infrastructure.xiaox.receipts import call_feedback
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.test_application.test_xiaox_tools import _invoke
from tests.test_application.test_xiaox_tools import bridge_setup as bridge_setup


@pytest.mark.parametrize(
    "error,kind",
    [(TimeoutError, "transient"), (PermissionError, "permission"), (ImportError, "permanent")],
)
@pytest.mark.parametrize("started", [True, False])
def test_dispatch_failure_reopens_with_original_stage(
    bridge_setup, monkeypatch, error, kind, started
):
    setup = bridge_setup
    dispatched = []

    def fail(run_id):
        dispatched.append(run_id)
        if started:
            child = setup.store.repository.get(run_id)
            child.steps[0].status = "running"
            child.steps[0].attempt_count = 1
            setup.store.repository.save(child)
        raise error("private diagnostic")

    monkeypatch.setattr(setup.bridge.orchestrator, "execute_dispatched_run", fail)
    result = _invoke(
        setup.bridge,
        setup.grant.mcp_token,
        "execute_action",
        {"tool_id": "customers", "action": "query", "params": {}, "call_id": "first"},
    )
    reopened = XiaoxBindingStore(SQLAlchemyAgentRunRepository(session_factory=setup.actor.factory))
    (original,) = reopened.receipt_snapshot(setup.run.run_id)
    feedback = call_feedback(reopened.get(setup.run.run_id), "first")
    assert dispatched == [result["run_id"]] == [feedback["child_run_id"]]
    child = reopened.repository.get(result["run_id"])
    assert child.metadata["worker_failure_event_id"] in {e.event_id for e in child.events}
    for view in (result, result["feedback"], original["receipt"], feedback):
        assert view["failure_stage"] == ("execution_unknown" if started else "dispatch")
        assert view["failure_kind"] == kind
        assert view["error_code"] == "worker_execution_failed"
        assert "private diagnostic" not in json.dumps(view)
    assert feedback["replay_original_call"] is False
    if started:
        assert result["reconciliation_required"] is True
        assert feedback["allowed_actions"] == ["task_evidence"]
    else:
        assert result["status"] == "failed"
        assert feedback["disposition"] == "replan_remaining"

        assert terminal_read_failure([original])
        text = read_failure_message([original])
        assert "未启动" in text
        assert {"permission": "权限不足", "transient": "暂时不可用", "permanent": "检查服务配置"}[
            kind
        ] in text
        for key in ("child_run_id", "child_task_id"):
            assert "未启动" not in read_failure_message([{**original, key: "other"}])
        assert not worker_failure(child, {**original, "read_only": False})
        assert not worker_failure(child, {**original, "child_run_id": "other"})
        child.final_output["business_result"]["success"] = True
        assert not worker_failure(child, original)
    child.metadata["worker_failure_event_id"] = "stale"
    assert not worker_failure(child, original)
