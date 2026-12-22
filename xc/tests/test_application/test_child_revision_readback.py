"""Unusable revision history must not hide sibling work or publish old success."""

import copy
from types import SimpleNamespace

import pytest

from app.application.agent_orchestrator import run_repository
from app.application.agent_orchestrator.run_audit_scope import child_result_state
from app.application.agent_orchestrator.run_lifecycle import requires_retry_reconciliation
from app.application.agent_orchestrator.run_models import AgentRun, AgentStep
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.task_execution_models import (
    dispatched_run_state,
    resumed_execution_state,
)
from app.application.agent_orchestrator.task_models import task_from_run
from app.application.ai_chat import dialogue_memory as memory
from app.application.approval_workspace.outcomes import run_execution_receipt
from app.application.employee_runtime.scheduler_canonical import receipt
from app.db.models.user import Session as UserSession
from app.domain.task_lifecycle.results import execution_result_pending_state
from app.fastapi_routes.domains.agent.route_support import public_run_dict
from app.fastapi_routes.domains.agent.task_routes import _task_envelope
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.test_application.test_conversation_mod_recovery import mod_histories as mod_histories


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


@pytest.mark.parametrize("customers", [0, 100, 300])
def test_wide_plan_checks_every_original_step_and_projected_output(
    mod_histories, monkeypatch, tmp_path, customers
):
    actors, client = mod_histories
    actor = actors["private-a"]
    monkeypatch.setenv("XCAGI_DIALOGUE_MEMORY_DIR", str(tmp_path / "turn-memory"))
    context = dict(actor.context, local_user_id=actor.user_id, session_id="shared", turn_id="wide")
    assert memory.prepare_chat_turn("核对各步回执", context) is None
    run = _run("核对各步回执", **context)
    run.user_id = str(actor.user_id)
    run.steps = [
        AgentStep(
            str(i), "customers", "query", status="completed",
            output={"success": True, "data": {"status": "cancelled"}},
        )
        for i in range(300)
    ]
    run.final_output = {"node_outputs": {step.node_id: step.output for step in run.steps}}
    expected = "最后一步已完成"
    run.final_output["node_outputs"]["299"]["message"] = expected
    if customers:
        report = "\n".join(f"明光-{i:05} EX-{i:05}" for i in range(customers))
        run.metadata["runtime_type"] = "xiaox"
        run.final_output["xiaox_result"] = {
            "runtime": "xiaox", "run_id": run.run_id, "execution_state": "completed", "ok": True,
            "business_completed": True,
            "output": report + "\npassword=fixture-secret\n" + expected,
            "goal_response": "内部核验内容",
        }
        expected = report + "\npassword=[已隐藏]\n" + expected
    SQLAlchemyAgentRunRepository(session_factory=actor.factory).save(run)
    reopened = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
    monkeypatch.setattr(run_repository, "get_agent_run_repository", lambda: reopened)
    memory.settle_chat_turn(run.message, context, {"run_id": run.run_id}, "running")
    run = reopened.get(run.run_id)
    nodes = run.final_output["node_outputs"]
    assert child_result_state(run) == "completed"
    path = "/api/conversations/shared?turn_id=wide"
    turn = client.get(path, headers=actor.headers).json()["turn_receipt"]
    assert turn["message"] == expected and turn["status"] == "completed"
    assert dispatched_run_state(run) == ("succeeded", "")
    assert run_execution_receipt(run)["success"]
    assert not task_from_run(run).metadata["reconciliation_required"]
    assert not public_run_dict(run, lite=True)["outcome_uncertain"]
    with actor.factory.begin() as db:
        db.get(UserSession, actor.session_row_id).entitled_mod_ids_json = "[]"
    denied = client.get(path, headers=actor.headers)
    assert denied.status_code == 403 and "最后一步" not in denied.text and "明光-" not in denied.text
    run.steps[0].output["outcome_unknown"] = True
    assert child_result_state(run) == dispatched_run_state(run)[0] == "unknown"
    del run.steps[0].output["outcome_unknown"]
    run.status = "waiting_user"
    for flag, state in (("requires_token", "waiting_auth"), ("needs_user_input", "waiting_input")):
        nodes["299"][flag] = True
        assert resumed_execution_state(run) == dispatched_run_state(run)[0] == state
        nodes["299"].pop(flag)
    run.status = "completed"
    nodes["299"]["pending_approval"] = True
    assert child_result_state(run) == dispatched_run_state(run)[0] == "waiting_approval"
    run.steps[-1].output["outcome_unknown"] = True
    assert child_result_state(run) == dispatched_run_state(run)[0] == "unknown"
    oversized = {"outputs": [{"success": True} for _ in range(256)]}
    assert execution_result_pending_state(oversized) == "unknown"
    run.steps[-1].output = oversized
    assert child_result_state(run) == run_execution_receipt(run)["execution_state"] == "unknown"
    run.steps[-1].output = {"success": True}
    nodes["299"] = oversized
    assert child_result_state(run) == dispatched_run_state(run)[0] == "unknown"
