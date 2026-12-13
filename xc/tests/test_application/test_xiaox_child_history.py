"""Reopened native calls must preserve sibling evidence when a child is unreadable."""

import json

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
        {"plan_revision": "broken"},
        {"plan_revision": {"history": 1}},
        {"plan_revision": {"history": ["broken"]}},
        {"plan_revision": {"history": [{"plan": "broken"}]}},
        {"plan_revision": {"history": [{"plan": {"metadata": "broken"}}]}},
        {"plan_revision": {"superseded_step_ids": [{}]}},
        {"xiaox_runtime": {"calls": ["bad"]}},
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
        assert broken["error_code"] == "child_history_unreadable"
        assert broken["failure_stage"] == "receipt_readback"
        assert "result_manifest" not in broken
        assert reopened.get(setup.run.run_id).run.metadata["ai_cost_units_total"] == before
    feedback = call_feedback(reopened.get(setup.run.run_id), "lookup")
    assert feedback["allowed_actions"] == ["task_evidence"]
    assert feedback["replay_original_call"] is False
    assert len(reopened.repository.list_recent()) == 3
    stored = reopened.repository.get(children["lookup"])
    assert all(stored.metadata[key] == value for key, value in damage.items())


@pytest.mark.parametrize(
    "damage", [{"plan_revision": "broken"}, {"plan_revision": {"history": [1]}}]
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
