"""Reopened native calls must preserve sibling evidence when a child is unreadable."""

import json
from copy import deepcopy

import pytest

from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.db.models.agent import AgentRunRecord
from app.infrastructure.xiaox.binding import XiaoxBindingStore
from app.infrastructure.xiaox.receipts import call_feedback
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.test_application.test_xiaox_tools import _invoke
from tests.test_application.test_xiaox_tools import bridge_setup as bridge_setup


@pytest.mark.parametrize(
    "damage",
    [
        {"plan_revision": {"version": 1, "history": [{"plan": {"nodes": [None]}}]}},
        {"plan_revision": {"version": 1, "history": [{"plan": {"nodes": {"0": {}}}}]}},
        {"plan": {"nodes": ["broken"]}},
        {"plan": {"nodes": [{"node_id": []}]}},
        {"plan_revision": "broken"},
        {"plan_revision": {"history": 1}},
        {"plan_revision": {"history": ["broken"]}},
        {"plan_revision": {"history": [{"plan": "broken"}]}},
        {"plan_revision": {"history": [{"plan": {"metadata": "broken"}}]}},
        {"plan_revision": {"superseded_step_ids": [{}]}},
        {"xiaox_runtime": {"calls": ["bad"]}},
        *({"ai_cost_units_total": value} for value in ("bad", {}, [1], True, -1, 1.25, None)),
    ],
)
def test_damaged_child_cannot_interrupt_native_receipt_snapshot(bridge_setup, damage):
    setup = bridge_setup
    children = {}
    for key in ("lookup", "refine"):
        reply = _invoke(
            setup.bridge,
            setup.grant.mcp_token,
            "execute_action",
            {
                "tool_id": "customers",
                "action": "query",
                "params": {"keyword": key},
                "call_id": key,
            },
        )
        assert reply["verified"] is True
        children[key] = reply["run_id"]

    with setup.actor.factory.begin() as db:
        row = db.get(AgentRunRecord, children["lookup"])
        payload = json.loads(row.payload_json)
        payload["metadata"].update(damage)
        row.payload_json = json.dumps(payload)

    reopened = XiaoxBindingStore(SQLAlchemyAgentRunRepository(session_factory=setup.actor.factory))
    before = reopened.get(setup.run.run_id).run.metadata["ai_cost_units_total"]
    for _ in range(2):
        results = {
            row["call_id"]: row["receipt"] for row in reopened.receipt_snapshot(setup.run.run_id)
        }
        assert results["refine"]["verified"] is True
        assert results["refine"]["run_id"] == children["refine"]
        broken = results["lookup"]
        assert broken["status"] == "unknown"
        assert broken["run_id"] == children["lookup"]
        assert broken["verified"] is False and broken["retryable"] is False
        assert broken["reconciliation_required"] is True
        if "ai_cost_units_total" in damage:
            assert "费用" in broken["message"]
            assert "ai_cost_units_total" not in broken
        assert broken["error_code"] == "child_history_unreadable"
        assert "result_manifest" not in broken
        assert reopened.get(setup.run.run_id).run.metadata["ai_cost_units_total"] == before
    feedback = call_feedback(reopened.get(setup.run.run_id), "lookup")
    assert feedback["allowed_actions"] == ["task_evidence"]
    assert feedback["replay_original_call"] is False
    assert len(reopened.repository.list_recent()) == 3
    stored = reopened.repository.get(children["lookup"])
    assert all(stored.metadata[key] == value for key, value in damage.items())


@pytest.mark.parametrize(
    "damage",
    [
        {"plan_revision": "broken"},
        {"plan_revision": {"history": [1]}},
        {"ai_cost_units_total": "damaged"},
        {"ai_cost_units_total": -1},
    ],
)
def test_damaged_history_cannot_supply_a_lost_binding(bridge_setup, damage):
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
    assert original["pending_approval"] is True
    setup.store.update(
        setup.run.run_id,
        lambda _run, metadata: metadata["calls"]["original"].update(child_run_id=""),
    )
    with setup.actor.factory.begin() as db:
        row = db.get(AgentRunRecord, original["run_id"])
        payload = json.loads(row.payload_json)
        payload["metadata"].update(damage)
        row.payload_json = json.dumps(payload)
    reopened = XiaoxBindingStore(SQLAlchemyAgentRunRepository(session_factory=setup.actor.factory))
    snapshot = reopened.receipt_snapshot(setup.run.run_id)[0]
    assert snapshot["child_run_id"] == snapshot["receipt"]["run_id"] == ""
    assert snapshot["receipt"]["status"] == "unknown"
    assert snapshot["receipt"]["retryable"] is False
    assert reopened.repository.get(original["run_id"]).tool_calls == []
    assert len(reopened.repository.list_recent()) == 2


def _revision_pair():
    from app.application.agent_orchestrator.run_models import AgentRun, AgentStep
    from app.infrastructure.xiaox.binding import canonical_digest

    action = {"tool_id": "customers", "action": "query", "params": {"keyword": "lookup"}}
    node = {"node_id": "one", **action}
    child = AgentRun(
        user_id="user",
        message="lookup",
        steps=[AgentStep(**node)],
        metadata={
            "plan": {"nodes": [node]},
            "plan_revision": {"version": 1, "history": [{"plan": {"nodes": [node]}}]},
            "task_context": {"task_id": "task"},
        },
    )
    call = {
        "child_run_id": child.run_id,
        "child_task_id": "task",
        "fingerprint": canonical_digest(action),
    }
    parent = AgentRun(
        user_id="user", message="parent", metadata={"xiaox_runtime": {"calls": {"one": call}}}
    )
    return child, parent, call


@pytest.mark.parametrize("position", ["original", "current"])
@pytest.mark.parametrize(
    "nodes", [[], 1, "x", {"0": {}}, [None], ["x"], [[]], [1], [{"node_id": []}]]
)
def test_revision_matcher_rejects_damaged_graph_without_changing_original(position, nodes):
    from app.infrastructure.xiaox.hierarchy_tools import _task_workspace_parent_context
    from app.infrastructure.xiaox.plan_revisions import revised_receipt_matches

    child, parent, call = _revision_pair()
    assert revised_receipt_matches(child, call)
    assert not revised_receipt_matches(child, {**call, "fingerprint": "different"})
    plan = child.metadata["plan"]
    if position == "original":
        plan = child.metadata["plan_revision"]["history"][0]["plan"]
    plan["nodes"] = nodes
    original = deepcopy((child.metadata, child.steps, parent.metadata))
    context = {"workspace_id": "original"}
    assert revised_receipt_matches(child, call) is False
    assert _task_workspace_parent_context(child, parent, context) is context
    assert context == {"workspace_id": "original"}
    assert (child.metadata, child.steps, parent.metadata) == original


@pytest.mark.parametrize("damage", ["nodes", "steps", "dependencies", "empty"])
def test_same_fingerprint_still_requires_one_active_step_per_node(damage):
    from app.infrastructure.xiaox.plan_revisions import revised_receipt_matches

    child, _, call = _revision_pair()
    nodes = child.metadata["plan"]["nodes"]
    if damage == "nodes":
        nodes.append(deepcopy(nodes[0]))
    elif damage == "steps":
        child.steps.append(deepcopy(child.steps[0]))
    elif damage == "dependencies":
        nodes[0] = {**nodes[0], "depends_on": {}}
    else:
        nodes.clear()
        child.steps.clear()
    assert revised_receipt_matches(child, call) is False


@pytest.mark.parametrize(
    ("reported", "tool", "model", "expected"),
    [("7", 1, 2, 7), (1.0, 2, 3, 5), (0, -1, 2, None), (0, 2, -1, None)],
)
def test_child_cost_requires_valid_amounts_before_comparing_totals(reported, tool, model, expected):
    from app.application.agent_orchestrator.run_models import AgentRun, LLMCall, ToolCall
    from app.infrastructure.xiaox.receipts import _child_cost_units

    run = AgentRun(user_id="fixture", message="核对原调用")
    run.metadata["ai_cost_units_total"] = reported
    run.tool_calls.append(ToolCall("step", "node", "customers", "query", cost_units=tool))
    run.llm_calls.append(LLMCall(cost_units=model))
    assert _child_cost_units(run) == expected
