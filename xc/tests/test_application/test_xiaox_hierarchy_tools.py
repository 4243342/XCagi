"""MCP and SQL hierarchy boundaries, without real-model acceptance claims."""

from __future__ import annotations

import copy
import time

import pytest
from jsonschema import Draft202012Validator

from app.infrastructure.xiaox.binding import XiaoxBindingError
from app.infrastructure.xiaox.tools import XiaoxToolBridge, mcp_tool_definitions
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.test_application.test_xiaox_binding import binding_error
from tests.test_application.test_xiaox_tools import bridge_setup as bridge_setup


def _proposal(setup, names=("inspect",), **node_fields):
    row = setup.bridge.invoke(
        setup.grant.mcp_token, "capability_describe", {"tool_id": "customers", "action": "query"}
    )["capability"]
    return {
        "expected_version": 0,
        "reason": "One capability resolves the goal",
        "strategy": "direct",
        "nodes": [
            {
                "node_id": name,
                "goal": "Inspect customer records" if name == "inspect" else f"Find customer {name}",
                "kind": "atomic",
                "covers": ["original"],
                "capability": {key: row[key] for key in ("tool_id", "action", "schema_digest")},
                **node_fields,
            }
            for name in names
        ],
    }


def test_live_scope_before_plan_commit(bridge_setup, monkeypatch):
    from unittest.mock import Mock

    setup = bridge_setup
    valid = _proposal(setup, ("inspect", "other"))
    check = Mock(wraps=setup.bridge.authorized_action_spec)
    monkeypatch.setattr(setup.bridge, "authorized_action_spec", check)
    for field, value, code in [
        ("schema_digest", "0" * 64, "schema_changed"),
        ("tool_id", "unregistered", "capability_not_found"),
    ]:
        invalid = copy.deepcopy(valid)
        invalid["nodes"][-1]["capability"] = {**invalid["nodes"][-1]["capability"], field: value}
        with binding_error(code):
            setup.bridge.invoke(setup.grant.mcp_token, "task_plan_revise", invalid)
    assert "runtime_hierarchy" not in setup.store.get(setup.run.run_id).run.metadata
    result = setup.bridge.invoke(setup.grant.mcp_token, "task_plan_revise", valid)
    # One lookup for a bad digest, two for different tools, one per prepare and commit.
    assert check.call_count == 5
    assert result["success"] and not result["verified"] and result["planning_only"]
    assert result["hierarchy"]["version"] == 1 and not result["hierarchy"]["completed"]


@pytest.fixture
def sibling_reads(bridge_setup):
    names = ("lookup", "refine", "finish", "later")
    proposal = _proposal(bridge_setup, names)
    proposal["nodes"][-1]["depends_on"] = ["refine"]
    bridge_setup.bridge.invoke(bridge_setup.grant.mcp_token, "task_plan_revise", proposal)
    capability = proposal["nodes"][0]["capability"]
    return {k: dict(capability, params={"keyword": k}, goal_node_id=k) for k in names}


def test_sibling_reads_keep_live_dependency_and_budget_checks(bridge_setup, monkeypatch, sibling_reads):
    store, grant, args = bridge_setup.store, bridge_setup.grant, sibling_reads
    generation = grant.binding.metadata["generation"]

    def claim(name):
        return store.claim_call(
            grant.binding.run_id, name, read_only=True, generation=generation, **args[name]
        )

    ids = []
    for name in ("lookup", "refine"):
        result = bridge_setup.bridge.invoke(grant.mcp_token, "execute_action", args[name])
        assert result["verified"]
        ids.append(result["run_id"])
    assert not claim("lookup")[1]  # Alias shares its original read.
    many, get = store.repository.get_many, store.repository.get
    batches = []

    def read_many(keys):
        batches.append(sorted(keys))
        rows = many(keys)
        if len(batches) == 1:
            rows[ids[0]].metadata["runtime_context"]["tenant_id"] = "another"
        elif len(batches) == 3:
            rows.pop(ids[1])  # Budget fence must not reuse the earlier observation.
        return rows

    monkeypatch.setattr(store.repository, "get_many", read_many)
    for code in ("owner_changed", "subtask_budget_unknown"):
        with binding_error(code):
            claim("finish")
    with monkeypatch.context() as patch:
        patch.setattr(store.repository, "get", lambda key: None if key == ids[1] else get(key))
        with binding_error("hierarchy_dependency_pending"):
            claim("later")
    assert batches == [sorted(ids)] * 3
    monkeypatch.setattr(store.repository, "get_many", None)
    assert claim("finish")[1]


@pytest.mark.parametrize(
    "node, error",
    [
        ("refine", None),
        ("missing", "hierarchy_capability_mismatch"),
        ("later", "hierarchy_dependency_pending"),
    ],
)
def test_repeated_customer_query_respects_goal_binding(bridge_setup, sibling_reads, node, error):
    setup = bridge_setup

    def read(goal, identity):
        args = dict(sibling_reads["lookup"], goal_node_id=goal, call_id=identity)
        return setup.bridge.invoke(setup.grant.mcp_token, "execute_action", args)

    first = read("lookup", "a")
    assert first["verified"]
    if error:
        with binding_error(error):
            read(node, "b")
        assert set(setup.store.get(setup.run.run_id).metadata["calls"]) == {"a"}
        return
    second = read(node, "b")
    assert second["call_id"] == "b" and second["verified"] and second["run_id"] != first["run_id"]
    assert setup.store.get(setup.run.run_id).metadata["calls"]["b"]["goal_node_id"] == node
    assert read(node, "b")["run_id"] == second["run_id"]
    with binding_error("hierarchy_call_conflict"):
        read(node, "a")
    assert len(setup.store.repository.list_recent()) == 3


def test_repeated_customer_query_cannot_rebind_an_occupied_id(bridge_setup, mocker):
    setup = bridge_setup
    capability = _proposal(setup)["nodes"][0]["capability"]

    def read(keyword, identity):
        args = dict(capability, params={"keyword": keyword}, call_id=identity)
        return setup.bridge.invoke(setup.grant.mcp_token, "execute_action", args)

    first, second = read("lookup", "a"), read("refine", "b")
    assert first["verified"] and second["verified"]
    assert read("lookup", "a")["duplicate_suppressed"]
    with binding_error("call_conflict"):
        read("lookup", "b")
    many = mocker.patch.object(setup.store.repository, "get_many", return_value={})
    with binding_error("subtask_budget_unknown"):
        read("finish", "c")
    assert many.call_count == 1 and set(many.call_args.args[0]) == {first["run_id"], second["run_id"]}
    assert set(setup.store.get(setup.run.run_id).metadata["calls"]) == {"a", "b"}


def test_original_obligations_are_read_back_before_declaring_local_acceptance(bridge_setup):
    setup = bridge_setup
    before = setup.store.get(setup.run.run_id).run
    original = copy.deepcopy(before.metadata["runtime_goal_contract"]["obligations"]["goals"])
    read = setup.bridge.invoke(setup.grant.mcp_token, "task_plan_read", {})
    assert read["original_obligations"] == original
    assert read["original_obligations_status"] == "frozen"
    assert all(row["acceptance"] and row["source_id"] for row in read["original_obligations"])
    proposal = _proposal(setup)
    proposal["requirements"] = [
        {"requirement_id": row["goal_id"], "source": row["source"]} for row in original
    ]
    proposal["nodes"][0]["covers"] = [row["goal_id"] for row in original]
    setup.bridge.invoke(setup.grant.mcp_token, "task_plan_revise", proposal)
    after = setup.store.get(setup.run.run_id).run
    decision = after.metadata["replanning_decisions"][-1]
    assert decision["local_contract"]["status"] == "available"
    assert decision["local_contract"]["goal_ids"] == sorted(row["goal_id"] for row in original)
    assert after.metadata["xiaox_runtime"]["calls"] == {}
    assert not after.metadata.get("replanning_local_outcomes")
    assert after.metadata["runtime_goal_contract"] == before.metadata["runtime_goal_contract"]


def test_unbound_action_cannot_bypass_plan(bridge_setup):
    setup = bridge_setup
    proposal = _proposal(setup)
    setup.bridge.invoke(setup.grant.mcp_token, "task_plan_revise", proposal)
    args = {**proposal["nodes"][0]["capability"], "call_id": "bypass", "params": {}}
    with pytest.raises(XiaoxBindingError):
        setup.bridge.invoke(setup.grant.mcp_token, "execute_action", args)
    assert setup.store.get(setup.run.run_id).metadata["calls"] == {}
    assert len(setup.store.repository.list_recent()) == 1


def test_scoped_paging_does_not_dispatch(bridge_setup, monkeypatch):
    setup = bridge_setup
    proposal = _proposal(setup, [f"q{i}" for i in range(5)])
    setup.bridge.invoke(setup.grant.mcp_token, "task_plan_revise", proposal)
    calls = []
    monkeypatch.setattr(setup.bridge.orchestrator, "execute_dispatched_run", calls.append)
    seen, offset, digests = set(), 0, set()
    while offset is not None:
        page = setup.bridge.invoke(
            setup.grant.mcp_token, "task_plan_read", {"offset": offset, "limit": 2}
        )["hierarchy"]
        seen.update(page["nodes"])
        digests.add(page["digest"])
        offset = page["next_offset"]
    assert seen == {"root", *(f"q{i}" for i in range(5))}
    assert len(digests) == 1 and calls == []
    for args in ({"run_id": "another-owner"}, {"limit": True}):
        with pytest.raises(XiaoxBindingError):
            setup.bridge.invoke(setup.grant.mcp_token, "task_plan_read", args)


def test_context_narrowing_retains_authority(bridge_setup):
    setup = bridge_setup

    def populate(run, _metadata):
        run.metadata["runtime_context"].update(
            task_facts={"customer": "needed"},
            knowledge_context={"other": "private"},
            chat_approval_mode="manual",
        )

    setup.store.update(setup.run.run_id, populate)
    proposal = _proposal(setup, context_keys=["task_facts"])
    setup.bridge.invoke(setup.grant.mcp_token, "task_plan_revise", proposal)
    current = setup.store.get(setup.run.run_id)
    call, created = setup.store.claim_call(
        setup.run.run_id,
        "bound",
        **proposal["nodes"][0]["capability"],
        params={},
        read_only=True,
        generation=current.metadata["generation"],
        goal_node_id="inspect",
    )
    context = XiaoxToolBridge._child_context(current, call)
    assert created and context["task_facts"] == {"customer": "needed"}
    assert "knowledge_context" not in context
    for key in ("tenant_id", "user_id", "_actor_authorization", "chat_approval_mode"):
        assert context[key] == current.context[key]
    assert context["goal_node_id"] == "inspect"
    assert context["hierarchy_parent_node_id"] == "root" and context["hierarchy_plan_version"] == 1


@pytest.mark.parametrize("tool_id, action", [
    ("employee", "execute"), ("excel_analysis", "read"), ("excel_analysis", "structure"),
])
def test_generic_action_keeps_goal_identity_out_of_business_params(
    bridge_setup, monkeypatch, tool_id, action,
):
    setup, captured = bridge_setup, []

    def execute(_binding, args):
        captured.append(args)
        return {"success": False, "verified": False, "status": "not_started"}

    monkeypatch.setattr(setup.bridge, "_execute", execute)
    setup.bridge.invoke(
        setup.grant.mcp_token,
        "execute_action",
        {
            "tool_id": tool_id, "action": action, "call_id": "a", "schema_digest": "f" * 64,
            "goal_node_id": "inspect", "params": {"input": {}},
        },
    )
    assert captured[0]["goal_node_id"] == "inspect" and "goal_node_id" not in captured[0]["params"]


def test_strict_schema_allows_one_node_and_rejects_authority_flags():
    tools = {tool.name: tool for tool in mcp_tool_definitions()}
    validator = Draft202012Validator(tools["task_plan_revise"].input_schema)
    proposal = {
        "expected_version": 0,
        "reason": "Refine one goal",
        "nodes": [
            {
                "node_id": "discover",
                "goal": "Check requirements",
                "kind": "composite",
                "covers": ["original"],
            }
        ],
    }
    assert not list(validator.iter_errors(proposal))
    assert list(validator.iter_errors({**proposal, "approved": True}))
    assert "goal_node_id" in tools["execute_action"].input_schema["properties"]


def test_unverified_plan_history_cannot_bypass_original_run_scope(bridge_setup):
    from app.infrastructure.xiaox.hierarchy_tools import _hierarchy_strategy_history

    setup = bridge_setup
    setup.bridge.invoke(setup.grant.mcp_token, "task_plan_revise", _proposal(setup))
    history, status = _hierarchy_strategy_history(setup.bridge, setup.store.get(setup.run.run_id))
    assert history == [] and status["count"] == 0
    prior = setup.store.repository.get(setup.run.run_id)
    prior.status = "failed"
    setup.store.repository.save(prior)
    current = copy.deepcopy(setup.store.get(setup.run.run_id))
    current.run.run_id = "current-task"
    with binding_error("binding_missing"):
        _hierarchy_strategy_history(setup.bridge, current)


def test_native_history_reports_readback_failure_without_publishing_untrusted_advice(
    bridge_setup, monkeypatch
):
    setup = bridge_setup
    setup.bridge.invoke(setup.grant.mcp_token, "task_plan_revise", _proposal(setup))
    setup.store.update(
        setup.run.run_id, lambda _run, metadata: metadata.update(deadline_at=time.time() + 10)
    )
    monkeypatch.setattr(setup.bridge, "visible_actions", lambda *_: [])

    def unavailable(**_):
        raise TypeError("private evidence must stay in original SQL")

    monkeypatch.setattr("app.application.neuro_learning.recall_replanning_experiences", unavailable)
    result = setup.bridge.invoke(setup.grant.mcp_token, "task_plan_read", {})
    assert result["strategy_history"] == []
    assert result["strategy_history_recall"] == {
        "status": "BLOCKED",
        "reason": "TypeError",
        "count": 0,
    }


def test_native_history_current_action_change_withholds_the_old_scope(bridge_setup, monkeypatch):
    from types import SimpleNamespace

    from app.infrastructure.xiaox.hierarchy_tools import _hierarchy_strategy_history

    setup = bridge_setup
    setup.store.update(
        setup.run.run_id, lambda _run, metadata: metadata.update(deadline_at=time.time() + 10)
    )
    current = setup.store.get(setup.run.run_id)
    calls = []

    def actions(*_):
        calls.append(True)
        return [SimpleNamespace(tool_id="customers", action="query")] if len(calls) == 1 else []

    monkeypatch.setattr(setup.bridge, "visible_actions", actions)
    monkeypatch.setattr(
        "app.application.neuro_learning.recall_replanning_experiences",
        lambda **_: [{"source_event_id": "withheld"}],
    )
    history, status = _hierarchy_strategy_history(setup.bridge, current)
    assert history == [] and status["reason"] == "current_action_scope_changed"


def test_native_plan_reads_pin_approved_critic_and_honor_revocation(bridge_setup, monkeypatch):
    from app.domain.task_lifecycle.replanning import FEATURE_SCHEMA, STRATEGIES

    setup, seen = bridge_setup, []
    active = "original"
    revoked = False

    def predict(features, *, scope, policy_version=None):
        seen.append((scope, policy_version))
        assert len(features) == 16
        if revoked:
            return None
        version = policy_version or active
        return {
            "purpose": "replanning",
            "feature_schema": FEATURE_SCHEMA,
            "policy_version": version,
            "weights_sha256": "a" * 64 if version == "original" else "b" * 64,
            "outcome_predictions": dict.fromkeys(STRATEGIES, 0.5),
            "behavior_probability": None,
            "evidence_level": "MODEL_ASSERTION",
        }

    monkeypatch.setattr("app.neuro_bus.routing.policy_nn.predict_replanning_outcomes", predict)
    first = setup.bridge.invoke(setup.grant.mcp_token, "task_plan_read", {})["strategy_advice"]
    assert first["status"] == "ADVISORY" and first["permission_granted"] is False
    active = "replacement"
    again = setup.bridge.invoke(setup.grant.mcp_token, "task_plan_read", {})["strategy_advice"]
    assert again["policy_version"] == first["policy_version"] == "original"
    assert again["pin_sha256"] == first["pin_sha256"]
    revoked = True
    blocked = setup.bridge.invoke(setup.grant.mcp_token, "task_plan_read", {})["strategy_advice"]
    assert blocked["status"] == "BLOCKED" and "outcome_predictions" not in blocked
    assert len({scope for scope, _ in seen}) == 1
    assert setup.store.get(setup.run.run_id).metadata["calls"] == {}


def test_absent_critic_stays_disabled_for_inflight_plan(bridge_setup, monkeypatch):
    setup = bridge_setup
    monkeypatch.setattr(
        "app.neuro_bus.routing.policy_nn.predict_replanning_outcomes",
        lambda *_args, **_kwargs: None,
    )
    first = setup.bridge.invoke(setup.grant.mcp_token, "task_plan_read", {})["strategy_advice"]
    assert first["status"] == "UNAVAILABLE"

    def unexpected(*_args, **_kwargs):
        raise AssertionError("a rollout must not change the in-flight absence pin")

    monkeypatch.setattr("app.neuro_bus.routing.policy_nn.predict_replanning_outcomes", unexpected)
    assert (
        setup.bridge.invoke(setup.grant.mcp_token, "task_plan_read", {})["strategy_advice"] == first
    )


@pytest.mark.parametrize("approved", [True, False])
def test_first_direct_revision_pins_critic_before_original_decision(
    bridge_setup, monkeypatch, approved
):
    from app.domain.task_lifecycle.replanning import (
        CRITIC_KEY,
        DECISIONS_KEY,
        FEATURE_SCHEMA,
        STRATEGIES,
    )

    setup = bridge_setup
    identity = {
        "purpose": "replanning",
        "feature_schema": FEATURE_SCHEMA,
        "policy_version": "original",
        "weights_sha256": "a" * 64,
    }

    def predict(_features, *, scope, policy_version=None):
        assert scope and policy_version in {None, "original"}
        return (
            {
                **identity,
                "outcome_predictions": dict.fromkeys(STRATEGIES, 0.5),
                "behavior_probability": None,
                "evidence_level": "MODEL_ASSERTION",
            }
            if approved
            else None
        )

    monkeypatch.setattr("app.neuro_bus.routing.policy_nn.predict_replanning_outcomes", predict)
    result = setup.bridge.invoke(setup.grant.mcp_token, "task_plan_revise", _proposal(setup))
    run = setup.store.get(setup.run.run_id).run
    pin, decision = run.metadata[CRITIC_KEY], run.metadata[DECISIONS_KEY][0]
    assert pin["identity"] == (identity if approved else None)
    assert decision["critic_pin_sha256"] == pin["sha256"]
    pin_ordinal = next(
        index
        for index, event in enumerate(run.events, 1)
        if event.event_type == "runtime.replanning_critic.pinned"
    )
    assert pin_ordinal < decision["event_sequence"]
    assert result["strategy_advice"]["status"] == ("ADVISORY" if approved else "UNAVAILABLE")

    def revoked(*_args, **_kwargs):
        if not approved:
            raise AssertionError("a previously absent critic must not adopt a new rollout")
        return None

    monkeypatch.setattr("app.neuro_bus.routing.policy_nn.predict_replanning_outcomes", revoked)
    later = setup.bridge.invoke(setup.grant.mcp_token, "task_plan_read", {})["strategy_advice"]
    assert later["status"] == ("BLOCKED" if approved else "UNAVAILABLE")
    assert setup.store.get(setup.run.run_id).run.metadata[CRITIC_KEY] == pin
