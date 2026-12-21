"""Unusable revision history must not hide sibling work or publish old success."""

import copy
from types import SimpleNamespace

import pytest

from app.application.agent_orchestrator.run_audit_scope import child_result_state
from app.application.agent_orchestrator.run_lifecycle import requires_retry_reconciliation
from app.application.agent_orchestrator.run_models import AgentRun
from app.application.agent_orchestrator.task_models import task_from_run
from app.application.employee_runtime.scheduler_canonical import receipt
from app.fastapi_routes.domains.agent.route_support import public_run_dict
from app.fastapi_routes.domains.agent.task_routes import _task_envelope


def _run(message, **context):
    return AgentRun(
        user_id="owner",
        message=message,
        status="completed",
        metadata={"runtime_context": {"tenant_id": "11", **context}},
        final_output={"message": message},
    )


@pytest.mark.parametrize(
    "damage",
    [
        {"plan_revision": "broken"},
        {"plan_revision": []},
        {"plan_revision": {"superseded_step_ids": 1}},
        {"plan_revision": {"superseded_step_ids": "old"}},
        {"plan_revision": {"superseded_step_ids": [{}]}},
        {"plan_revision": {"superseded_step_ids": [""]}},
        {"xiaox_runtime": {"calls": ["broken"]}},
        {"xiaox_runtime": {"calls": {"one": {"receipt": "broken"}}}},
    ],
)
def test_unreadable_history_does_not_block_sibling_or_publish_success(damage):
    parent = _run("parent")
    broken = _run("outdated", parent_run_id=parent.run_id)
    good = _run("current", parent_run_id=parent.run_id)
    broken.metadata.update(damage)
    children = {run.run_id: run for run in (broken, good)}
    parent.metadata["child_results"] = {key: {"status": "completed"} for key in children}
    original = copy.deepcopy(broken.metadata)
    view = public_run_dict(parent, read_run=children.get)["metadata"]["child_results"]
    assert view[good.run_id]["success"] is True
    assert view[good.run_id]["final_output"] == {"message": "current"}
    assert view[broken.run_id]["execution_state"] == "unknown"
    assert view[broken.run_id]["requires_reconciliation"] is True
    assert view[broken.run_id]["retryable"] is False
    assert view[broken.run_id]["final_output"] == {}
    assert child_result_state(broken) == "unknown"
    replay = receipt(broken, replay=True)
    assert replay["run_id"] == broken.run_id
    assert replay["success"] is False and replay["requires_reconciliation"] is True
    assert replay["state_dimensions"]["delivery_status"] == "withheld"
    assert broken.metadata == original and broken.status == "completed"


@pytest.mark.parametrize(
    "revision", [{}, {"superseded_step_ids": []}, {"superseded_step_ids": ["old"]}]
)
def test_valid_revision_still_reports_completed(revision):
    run = _run("current")
    run.metadata["plan_revision"] = revision
    assert child_result_state(run) == "completed"
    assert receipt(run, replay=True)["success"] is True


@pytest.mark.parametrize(
    "rows",
    [
        1,
        "broken",
        [{}, "broken"],
        [{"receipt": 1}],
        [{"receipt": {"state_dimensions": {"approval_status": []}}}],
    ],
)
def test_broken_business_receipts_do_not_look_complete(rows):
    run = _run("stale")
    run.final_output["xiaox_result"] = {"business_receipts": rows}
    replay = receipt(run, replay=True)
    assert replay["execution_state"] == "unknown"
    assert replay["success"] is False
    assert replay["state_dimensions"]["delivery_status"] == "withheld"


@pytest.mark.parametrize(
    "damage",
    [
        {"plan_revision": "broken"},
        {"xiaox_runtime": "broken"},
        {"xiaox_runtime": {"calls": ["broken"]}},
        {"xiaox_runtime": {"calls": {"one": "broken"}}},
        {"xiaox_runtime": {"calls": {"one": {"receipt": "broken"}}}},
    ],
)
@pytest.mark.parametrize("runtime_type", ["xiaox", "legacy"])
def test_detail_can_be_read_directly_when_history_is_damaged(damage, runtime_type):
    run = _run("stale")
    run.metadata.update({"runtime_type": runtime_type, "xiaox_runtime": {}, **damage})
    view = public_run_dict(run, read_run=lambda _: pytest.fail("unexpected read"))
    assert view["outcome_uncertain"] is True
    assert view["delivery_status"] == "withheld"
    assert view["final_output"] == {}
    assert view["call_receipts"] == []
    assert task_from_run(run).metadata["reconciliation_required"] is True
    assert run.final_output == {"message": "stale"}
    orchestrator = SimpleNamespace(list_task_runs=lambda **_: [run], get_run=lambda _: run)
    for status in ("failed", "paused"):
        run.status = status
        envelope = _task_envelope(orchestrator, task_from_run(run), executions={}, controls={})
        assert envelope["active_run"]["run_id"] == run.run_id
        assert envelope["capabilities"]["retry"] is False
        assert envelope["capabilities"]["resume"] is False
        assert envelope["capabilities"]["evidence"] is True
        assert requires_retry_reconciliation(run)


def test_wide_plan_checks_every_original_step_and_projected_output():
    from app.application.agent_orchestrator.run_models import AgentStep
    from app.domain.task_lifecycle.results import execution_result_pending_state

    run = _run("核对各步回执")
    run.steps = [
        AgentStep(
            node_id=str(i),
            tool_id="customers",
            action="query",
            status="completed",
            params={},
            output={"success": True, "data": {"status": "cancelled"}},
        )
        for i in range(300)
    ]
    nodes = {step.node_id: copy.deepcopy(step.output) for step in run.steps}
    run.final_output["node_outputs"] = nodes
    assert child_result_state(run) == "completed"
    nodes["299"]["pending_approval"] = True
    assert child_result_state(run) == "waiting_approval"
    run.steps[-1].output["outcome_unknown"] = True
    assert child_result_state(run) == "unknown"
    oversized = {"outputs": [{"success": True} for _ in range(256)]}
    assert execution_result_pending_state(oversized) == "unknown"
    run.steps[-1].output = oversized
    assert child_result_state(run) == "unknown"
    run.steps[-1].output = {"success": True}
    nodes["299"] = oversized
    assert child_result_state(run) == "unknown"
