"""SQL source withdrawal, late labels and native revision observations.

Conditional verified-root tests isolate the grader boundary; they do not claim
that the native fixture has completed a real business task.
"""

from __future__ import annotations

import asyncio
import copy
import json
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from app.application import neuro_learning as service
from app.application.agent_orchestrator.task_context import apply_task_context
from app.db.models.agent import AgentRunRecord
from app.db.models.neuro_event_log import NeuroEventLog
from app.db.models.task_lifecycle import TaskLifecycleIdempotency, TaskLifecycleRecord
from app.infrastructure import neuro_learning as storage
from app.neuro_bus.routing import learning_consumer as consumer
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_goal_review import cite_review_sources
from tests.fixtures.xiaox_goal_review import verifier as verifier
from tests.fixtures.xiaox_http_runtime import dynamic_chat_runtime as dynamic_chat_runtime
from tests.fixtures.xiaox_http_runtime import fixture_goal_review, fixture_task_complexity
from tests.fixtures.xiaox_http_runtime import runtime_entry as runtime_entry
from tests.test_application.test_agent_task_admission import (
    admission_sessions as admission_sessions,
)
from tests.test_application.test_xiaox_binding import make_binding
from tests.test_application.test_xiaox_hierarchy_binding import hierarchy_actor as hierarchy_actor
from tests.test_application.test_xiaox_hierarchy_binding import node, revise, revision
from tests.test_neuro_bus.test_learning_sql_recovery import (
    bind_decision,
    complete_native_source,
    rows,
    save_run,
    verified_run,
)
from tests.test_neuro_bus.test_learning_sql_recovery import ledger as ledger


@pytest.fixture
def local_replanning_sources(dynamic_chat_runtime, monkeypatch, tmp_path):
    """Original admission, SQL, MCP and verifier; only external SDK/model I/O is controlled."""
    from app.application.agent_runtime import gateway
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
    from app.infrastructure import experience_readback

    # These integration cases require a successful original SQL read before
    # checking evidence and withdrawal. Scheduling latency is covered separately
    # by the native deadline, saturation and cancellation tests.
    monkeypatch.setattr(experience_readback, "MAX_READBACK_SECONDS", 5.0)
    state = dynamic_chat_runtime
    factory = state.actor.factory
    for model in (NeuroEventLog, TaskLifecycleIdempotency, TaskLifecycleRecord):
        model.__table__.create(factory.kw["bind"], checkfirst=True)
    store = storage.LearningStore(factory)
    for module in (service, storage, consumer):
        monkeypatch.setattr(module, "get_learning_store", lambda: store)
    monkeypatch.setenv("XCAGI_ROUTING_POLICIES_DIR", str(tmp_path / "policies"))
    state.review = lambda prompt: cite_review_sources(
        fixture_goal_review(prompt, kind="read"), prompt["source_batch"]
    )
    counter = 0
    initial_strategy = "direct"
    product_keyword = "fixture-local-replanning"
    consult_history = False
    expected_event_id = None
    withdrawn_event_id = None

    def script(binding, _text):
        strategy = initial_strategy
        reason = "Use the original request span and current read capability"
        if consult_history or expected_event_id or withdrawn_event_id:
            plan_read = state.bridge.invoke(state.token, "task_plan_read", {})
            history = plan_read["strategy_history"]
            assert plan_read["planning_only"] and not plan_read["verified"]
            if withdrawn_event_id:
                assert plan_read["strategy_history_recall"]["status"] in {"RECALLED", "EMPTY"}, (
                    plan_read["strategy_history_recall"]
                )
                assert all(
                    withdrawn_event_id not in item["supporting_source_ids"] for item in history
                )
            if expected_event_id:
                assert plan_read["strategy_history_recall"]["status"] == "RECALLED"
                advice = next(
                    item for item in history if expected_event_id in item["supporting_source_ids"]
                )
                assert advice["source"] == "verified_replanning_sql_readback"
                assert advice["root_outcome"]["status"] == "unknown"
                assert advice["root_outcome"]["success"] is None
                assert advice["conflict_outcome_scope"] == "local_outcome"
                assert advice["local_outcome"]["success"] is True
                assert advice["local_outcome"]["independent"] is True
                assert not advice["training_eligible"] and not advice["applicability_verified"]
                assert not advice["permission_granted"]
            for advice in history:
                if advice["planning_use"] == "consider_strategy":
                    strategy = advice["strategy"]
                    reason = "Apply independently verified prior experience " + advice["source_event_id"]
                    break
        source = binding.run.metadata["runtime_goal_contract"]["request"]["text"]
        assessed = state.assess(fixture_task_complexity(source=source, tools=["products.query"]))
        assert assessed["success"], assessed
        capability = state.bridge.invoke(
            state.token, "capability_describe", {"tool_id": "products", "action": "query"}
        )["capability"]
        planned = state.bridge.invoke(
            state.token,
            "task_plan_revise",
            {
                "expected_version": 0,
                "parent_node_id": "root",
                "reason": reason,
                "strategy": strategy,
                "requirements": [{"requirement_id": "query-request", "source": source}],
                "nodes": [
                    {
                        "node_id": "inspect",
                        "goal": "Read the current product query result",
                        "kind": "atomic",
                        "covers": ["query-request"],
                        "capability": {
                            key: capability[key] for key in ("tool_id", "action", "schema_digest")
                        },
                    }
                ],
            },
        )
        assert planned["planning_only"] and planned["hierarchy"]["version"] == 1
        receipt = state.bridge.invoke(
            state.token,
            "execute_action",
            {
                "tool_id": "products",
                "action": "query",
                "params": {"keyword": product_keyword},
                "call_id": "local-query",
                "schema_digest": capability["schema_digest"],
                "goal_node_id": "inspect",
            },
        )
        assert receipt["verified"] is True, receipt
        state.receipts.append(receipt)
        products = receipt["tool_calls"][0]["output"]["data"]
        if products:
            return "；".join(f"{item['model_number']} 的档案数量为 {item['quantity']}" for item in products)
        return "已读取当前产品查询结果。"

    state.script = script

    def build(
        *,
        holdout: bool = False,
        historical=True,
        recall_event=None,
        exclude_event=None,
        defer_feedback=False,
        task="查询产品库存",
        strategy="direct",
        read_history=False,
        keyword="fixture-local-replanning",
    ):
        nonlocal counter, expected_event_id, withdrawn_event_id
        nonlocal initial_strategy, consult_history, product_keyword
        initial_strategy, consult_history, product_keyword = strategy, read_history, keyword
        expected_event_id, withdrawn_event_id = recall_event, exclude_event
        # Select request identities before admission. The host still creates and
        # binds every actual root; no stored root or evaluation gate is rewritten.
        while True:
            counter += 1
            context = {**state.actor.context, "turn_id": f"local-replanning-{counter}"}
            seed = {
                key: context.get(key)
                for key in (
                    "tenant_id",
                    "mod_id",
                    "active_mod_id",
                    "employee_id",
                    "parent_run_id",
                    "node_id",
                    "step_id",
                    "turn_id",
                )
            }
            expected_root = (
                "run_codex_" + canonical_digest({**seed, "owner": str(state.actor.user_id)})[:48]
            )
            if consumer._holdout({"extra": {"root_run_id": expected_root}}) is holdout:
                break
        with monkeypatch.context() as outage:
            if historical:
                from tests.fixtures.xiaox_http_runtime import seed_pre_receipt_job

                seed_pre_receipt_job(outage)
            if defer_feedback:
                original = service.record_verified_run_feedback

                def unavailable(*, run_id, user_id):
                    if run_id == expected_root:
                        raise OSError("learning store temporarily unavailable")
                    return original(run_id=run_id, user_id=user_id)

                outage.setattr(service, "record_verified_run_feedback", unavailable)
            result = asyncio.run(
                gateway.run_runtime_task_async(
                    task=task,
                    system_prompt="依据原始目标与当前权限执行，并独立核对业务结果。",
                    runtime_context=context,
                    allowed_actions=["products.query"],
                    completion_mode="business",
                    settings=state.settings,
                    _repository=state.repository,
                )
            )
        assert result.get("business_completed") is True, result
        run = state.repository.get(result["run_id"])
        assert run.run_id == run.metadata["task_context"]["root_run_id"] == expected_root
        if not historical:
            return run
        assert run.metadata.get("replanning_local_outcomes")
        scope = storage.scope_for(run.metadata["replanning_decisions"][0])
        rows = store.replanning_samples(scope, limit=500)
        samples = [row for row in rows if row["extra"]["run_id"] == run.run_id]
        if defer_feedback:
            assert not samples
            # Recover the original durable source; do not invoke the writer
            # manually or execute the original business task again.
            service.reconcile_verified_run_feedback()
            rows = store.replanning_samples(scope, limit=500)
            samples = [row for row in rows if row["extra"]["run_id"] == run.run_id]
        (sample,) = samples
        assert service.verify_replanning_sources(
            scope=sample["scope"], event_ids=[sample["event_id"]], store=store
        ) == [sample]
        return sample

    return SimpleNamespace(build=build, store=store, repository=state.repository, runtime=state)


def test_current_receipts_do_not_grant_independent_review_credit(local_replanning_sources):
    source = local_replanning_sources
    run = source.build(historical=False)
    assert run.metadata["runtime_completion_basis"] == "receipts"
    assert run.metadata["runtime_goal_verification"]["status"] == "not_required"
    assert not source.runtime.model_requests
    assert not run.metadata.get("replanning_local_outcomes")
    scope = storage.scope_for(run.metadata["replanning_decisions"][0])
    (sample,) = source.store.replanning_samples(scope, limit=500)
    assert sample["extra"]["run_id"] == run.run_id
    assert sample["reward"] is sample["success"] is None
    assert not sample["eligible"]
    assert not sample["extra"]["replanning_experience"]["training_eligible"]


@pytest.mark.parametrize("defer_feedback", [False, True])
def test_verified_experience_reaches_next_runtime_and_withdrawal_is_respected(
    local_replanning_sources, defer_feedback,
):
    fixture = local_replanning_sources
    first = fixture.build(defer_feedback=defer_feedback)
    second = fixture.build(recall_event=first["event_id"])
    assert first["extra"]["root_run_id"] != second["extra"]["root_run_id"]
    assert second["action"] == first["action"] == "direct"
    assert second["extra"]["replanning_experience"]["local_outcome"]["independent"] is True

    assert service.revoke_learning_evidence(
        identity=first["extra"],
        event_id=first["event_id"],
        reason="withdraw prior task experience",
    )["ok"]
    # The original completed hierarchy is still on disk. It must not bypass
    # the withdrawn learning source when a later task reads planning advice.
    assert fixture.repository.get(first["extra"]["run_id"]).status == "completed"
    third = fixture.build(recall_event=second["event_id"], exclude_event=first["event_id"])
    assert third["extra"]["root_run_id"] != second["extra"]["root_run_id"]
    assert third["extra"]["replanning_experience"]["local_outcome"]["independent"] is True


def test_next_runtime_changes_plan_from_verified_memory_and_reverts_after_withdrawal(
    local_replanning_sources,
):
    from app.db.models.product import Product

    fixture = local_replanning_sources
    actor = fixture.runtime.actor
    with actor.factory.begin() as db:
        db.add_all(
            Product(name=sku, model_number=sku, quantity=stock, tenant_id=actor.tenant_id)
            for sku, stock in (("SKU-A17", 17), ("SKU-B42", 42))
        )
    first = fixture.build(task="查询 SKU-A17 的产品档案", keyword="SKU-A17", strategy="serial")
    next_request = {
        "task": "查询 SKU-B42 的产品档案",
        "keyword": "SKU-B42",
        "strategy": "direct",
        "read_history": True,
    }
    second = fixture.build(**next_request)
    for row, sku, stock in ((first, "SKU-A17", 17), (second, "SKU-B42", 42)):
        parent = fixture.repository.get(row["extra"]["run_id"])
        child_ref, = parent.metadata["xiaox_runtime"]["calls"].values()
        child = fixture.repository.get(child_ref["child_run_id"])
        query, = child.tool_calls
        assert query.params["keyword"] == sku
        product, = query.output["data"]
        assert (product["model_number"], product["quantity"]) == (sku, stock)
        assert parent.final_output["xiaox_result"]["output"] == f"{sku} 的档案数量为 {stock}"

    assert first["action"] == second["action"] == "serial"
    first_id, second_id = first["event_id"], second["event_id"]
    assert first["extra"]["root_run_id"] != second["extra"]["root_run_id"]
    run = fixture.repository.get(second["extra"]["run_id"])
    revision, = (event for event in run.events if event.event_type == "runtime.hierarchy.revised")
    assert first_id in revision.data["proposal"]["reason"]
    local_a, local_b = (
        row["extra"]["replanning_experience"]["local_outcome"] for row in (first, second)
    )
    assert all(local["independent"] and local["success"] for local in (local_a, local_b))
    assert local_a["evidence_sha256"] != local_b["evidence_sha256"]
    for row in (first, second):
        assert service.revoke_learning_evidence(
            identity=row["extra"], event_id=row["event_id"], reason="withdraw prior plan evidence"
        )["ok"]
    control = fixture.build(**next_request)
    assert control["action"] == "direct" and control["success"] is True
    consumer.consume_learning_feedback(update_threshold=1)
    active = fixture.store.state(first["scope"])
    assert not active.get("active_policy")
    assert not active.get("candidate")
    assert first_id != second_id


def test_verified_local_results_group_by_obligation_before_root_context(
    local_replanning_sources, monkeypatch,
):
    fixture = local_replanning_sources
    grade_root = service._independent_run_outcome
    root_grades = {}
    next_root_success = True

    def conditional_root(run):
        grade = grade_root(run)
        success = root_grades.setdefault(run.run_id, next_root_success)
        return {**grade, "verified": success, "failed": not success}

    # Vary only the root grader. Every local decision is independently
    # verified and read back through its own original goal and child receipt.
    monkeypatch.setattr(service, "_independent_run_outcome", conditional_root)
    first = fixture.build()
    different = fixture.build(task="查询另一款产品的库存")
    next_root_success = False
    second = fixture.build()
    assert first["success"] is second["success"] is different["success"] is True
    assert first["extra"]["replanning_experience"]["root_outcome"]["success"] is True
    assert second["extra"]["replanning_experience"]["root_outcome"]["success"] is False
    identity = {key: first["extra"][key] for key in ("user_id", "tenant_id", "mod_id")}
    kwargs = {**identity, "allowed_actions": {"products.query"}}
    advice = service.recall_replanning_experiences(**kwargs)
    assert {frozenset(row["supporting_source_ids"]) for row in advice} == {
        frozenset((first["event_id"], second["event_id"])), frozenset((different["event_id"],))
    }
    assert all(row["conflict_outcome_scope"] == "local_outcome" for row in advice)
    assert all(row["conflict_status"] == "no_conflict_in_bounded_window" for row in advice)


@pytest.mark.parametrize(
    ("local_results", "conflict"),
    [([False], "no_conflict_in_bounded_window"), ([False, True], "mixed_observed_outcomes")],
)
def test_failed_or_conflicting_local_history_is_context_only(monkeypatch, local_results, conflict):
    from app.application import replanning_experience as experience

    # Exercise aggregation after source verification. Conditional root success
    # must not mask a local failure or make the strategy eligible for reuse.
    rows = []
    for index, success in enumerate(local_results):
        event_id = f"observed-{index}"
        projection = {
            "required_actions": ["products.query"],
            "decision": {
                "decision_id": event_id, "after_plan_digest": "plan",
                "before_state": {"counts": {}},
                "local_contract": {"obligation_sha256": {"item": "same-obligation"}},
            },
            "root_outcome": {"success": True},
            "local_outcome": {"success": success, "independent": True},
            "training_eligible": True, "accounting": {},
            "credit_assignment": "independently_verified_local_outcome",
            "interpretation": "observed_local_outcome_not_causal_strategy_advantage",
        }
        rows.append({
            "event_id": event_id,
            "action": "serial",
            "extra": {"replanning_experience": projection},
        })
    store = SimpleNamespace(replanning_samples=lambda scope: rows)
    monkeypatch.setattr(service, "get_learning_store", lambda: store)
    monkeypatch.setattr(experience, "verify_replanning_sources", lambda **kwargs: rows)
    advice, = service.recall_replanning_experiences(
        user_id="owner", tenant_id="tenant", mod_id="inventory", allowed_actions={"products.query"}
    )
    assert advice["conflict_outcome_scope"] == "local_outcome"
    assert advice["conflict_status"] == conflict
    assert advice["planning_use"] == "historical_context_only"
    assert not advice["training_eligible"] and not advice["permission_granted"]

    # A newer failed or conflicted obligation must not consume a one-slot
    # planning window when another obligation has a verified usable strategy.
    source = rows[0]["extra"]["replanning_experience"]
    older = {
        **source,
        "local_outcome": {"success": True, "independent": True},
        "decision": {
            **source["decision"],
            "decision_id": "earlier",
            "local_contract": {"obligation_sha256": {"item": "other-obligation"}},
        },
    }
    rows.insert(
        0, {"event_id": "earlier", "action": "serial", "extra": {"replanning_experience": older}}
    )
    kwargs = {"user_id": "owner", "tenant_id": "tenant", "mod_id": "inventory", "limit": 1}
    (best,) = service.recall_replanning_experiences(**kwargs, allowed_actions={"products.query"})
    assert (best["source_event_id"], best["planning_use"]) == ("earlier", "consider_strategy")
    assert service.recall_replanning_experiences(**kwargs, allowed_actions=set()) == []

    # Once the window already contains reusable evidence, keep the newer
    # failure/conflict visible even when another older success is available.
    rows.append(
        {"event_id": "newest", "action": "direct", "extra": {"replanning_experience": older}}
    )
    recent = service.recall_replanning_experiences(
        **{**kwargs, "limit": 2}, allowed_actions={"products.query"}
    )
    assert [row["source_event_id"] for row in recent] == [
        "newest",
        f"observed-{len(local_results) - 1}",
    ]
    assert recent[1]["planning_use"] == "historical_context_only"


def test_self_profile_account_history_revalidates_scoped_learning_evidence(
    local_replanning_sources,
):
    from app.application.workspace_self_profile import _account_history

    original = local_replanning_sources.build()
    scope = original["extra"]
    args = (scope["user_id"], scope["tenant_id"], scope["mod_id"], ["products.query"])
    history = _account_history(*args)
    assert history["status"] == "observed"
    assert original["event_id"] in {
        event for row in history["observations"] for event in row["supporting_source_ids"]
    }
    assert _account_history("different-owner", *args[1:])["status"] == "unknown"
    assert _account_history(args[0], "different-tenant", *args[2:])["status"] == "unknown"
    assert _account_history(*args[:3], [])["status"] == "unknown"
    assert service.revoke_learning_evidence(
        identity=scope, event_id=original["event_id"], reason="withdraw account history"
    )["ok"]
    assert _account_history(*args)["status"] == "unknown"


def test_original_local_outcome_writer_reaches_sql_feedback_without_routing_credit(
    local_replanning_sources,
):
    fixture = local_replanning_sources
    sample = fixture.build()
    projection = sample["extra"]["replanning_experience"]
    local = projection["local_outcome"]
    assert sample["purpose"] == "replanning" and sample["eligible"] is False
    assert sample["success"] is True and sample["reward"] is None
    assert projection["training_eligible"] is True
    assert local["status"] == "verified" and local["independent"] is True
    assert local["decision_id"] == sample["extra"]["decision_event_id"]
    assert local["action"] == sample["action"] == "direct"
    run = fixture.repository.get(sample["extra"]["run_id"])
    # Re-read the original SQL decision and settled judgment. Neither missing
    # declaration nor a mixed/cross-source judgment can acquire local credit.
    from app.domain.task_lifecycle.replanning_outcomes import (
        _judgments,
        _revision_goals,
        _selected_judgments,
    )

    decision = run.metadata["replanning_decisions"][0]
    original = decision["local_contract"]
    report = run.metadata["replanning_local_outcomes"][decision["decision_id"]]["report"]["review"]
    (row,) = _selected_judgments(original, report)
    assert row["goal_id"] != original["goal_ids"][0]
    for key, replacement in (
        ("source_span_ids", [*row["source_span_ids"], "objective@0:6"]),
        ("source_id", "objective"),
        ("source", "另一项用户请求"),
    ):
        foreign = {**report, "goals": [{**row, key: replacement}]}
        with pytest.raises(ValueError, match="predeclared original source"):
            _selected_judgments(original, foreign)
    # A historical digest used precisely these original verdict keys, excluding
    # span annotations even if an old model happened to return one.
    historical = _judgments(report)
    assert "source_span_ids" not in historical["goals"][0]
    assert historical == _judgments({**report, "goals": [{**row, "source_span_ids": []}]})
    assert _judgments(report, source_spans=True) != _judgments(
        {**report, "goals": [{**row, "source_span_ids": []}]}, source_spans=True
    )
    assert _revision_goals(run, {"requirements": [{}]}, decision) == ({}, {})
    assert _revision_goals(
        run, run.metadata["runtime_hierarchy"], {**decision, "event_sequence": 1}
    ) == ({}, {})
    repeated = service.record_verified_run_feedback(run_id=run.run_id, user_id=run.user_id)
    assert repeated["replanning_inserted"] == 0
    original_result = copy.deepcopy(run.final_output)
    assert service.revoke_learning_evidence(
        identity=sample["extra"],
        event_id=sample["event_id"],
        reason="withdraw original local proof",
    )["ok"]
    assert not service.verify_replanning_sources(
        scope=sample["scope"], event_ids=[sample["event_id"]], store=fixture.store
    )
    assert fixture.repository.get(run.run_id).final_output == original_result


def test_previous_review_credits_plan_sources_independently_of_reviewer_ids():
    from app.domain.task_lifecycle.replanning_outcomes import _satisfied_before

    request = {
        "plan-A": {"source_id": "request", "span_id": "request@0:2"},
        "plan-B": {"source_id": "request", "span_id": "request@2:4"},
    }
    report = {
        "goals": [
            {
                "goal_id": "plan-B",
                "source_id": "request",
                "source_span_ids": ["request@0:2"],
                "status": "satisfied",
            },
            {
                "goal_id": "plan-A",
                "source_id": "request",
                "source_span_ids": ["request@2:4"],
                "status": "unmet",
            },
        ]
    }
    assert _satisfied_before(report, request) == {"plan-A"}
    assert _satisfied_before(report, None) == {"plan-B"}


@pytest.mark.parametrize("missing", ["verification_model_request", "child_verification"])
def test_original_local_outcome_loses_training_authority_when_original_source_is_removed(
    local_replanning_sources,
    missing,
):
    from app.domain.task_lifecycle.replanning_outcomes import validated_local_outcome

    fixture = local_replanning_sources
    sample = fixture.build()
    run = fixture.repository.get(sample["extra"]["run_id"])
    decision = run.metadata["replanning_decisions"][0]
    assert validated_local_outcome(run, decision)["success"] is True
    observation = run.metadata["replanning_local_outcomes"][decision["decision_id"]]
    original_result = copy.deepcopy(run.final_output)
    with fixture.runtime.actor.factory.begin() as db:
        record = db.get(AgentRunRecord, run.run_id)
        raw = json.loads(record.payload_json)
        if missing == "verification_model_request":
            del raw["metadata"]["xiaox_runtime"]["model_requests"][
                observation["model_source"]["request_id"]
            ]
            record.payload_json = json.dumps(raw, ensure_ascii=False)
        else:
            # Keep the entire parent and its frozen receipt unchanged. A live
            # child source check must detect withdrawal beyond the parent hash.
            before = record.payload_json
            call = next(iter(raw["metadata"]["xiaox_runtime"]["calls"].values()))
            child = db.get(AgentRunRecord, call["child_run_id"])
            payload = json.loads(child.payload_json)
            assert payload["tool_calls"][0]["metadata"].pop("verification")
            child.payload_json = json.dumps(payload, ensure_ascii=False)
            assert record.payload_json == before
    current = fixture.repository.get(run.run_id)
    invalid = validated_local_outcome(current, current.metadata["replanning_decisions"][0])
    if missing == "verification_model_request":
        assert invalid["status"] == "unknown" and invalid["success"] is None
    else:
        assert invalid["status"] == "verified", "the pure domain cannot read another SQL run"
    assert not service.verify_replanning_sources(
        scope=sample["scope"], event_ids=[sample["event_id"]], store=fixture.store
    )
    assert current.final_output == original_result


@pytest.fixture
def native_source(hierarchy_actor, monkeypatch):
    factory = hierarchy_actor.factory
    for model in (NeuroEventLog, TaskLifecycleIdempotency, TaskLifecycleRecord):
        model.__table__.create(factory.kw["bind"], checkfirst=True)
    for module in (service, storage, consumer):
        monkeypatch.setattr(module, "get_learning_store", lambda: storage.LearningStore(factory))
    bindings, run, grant = make_binding(hierarchy_actor)

    def admit(current, _metadata):
        # The real gateway freezes task identity before any hierarchy revision.
        # make_binding exercises grants directly, so supply that host admission here.
        apply_task_context(current, current.metadata.get("runtime_context"))

    bindings.update(run.run_id, admit, generation=grant.binding.metadata["generation"])
    revised = revise(bindings, run, grant, revision(node())).run
    revised.status = "completed"
    revised.add_event("run.completed")
    bindings.repository.save(revised)
    return storage.LearningStore(factory), bindings.repository.get(run.run_id), factory


def test_native_original_decision_is_durable_unknown_context_not_processor_credit(native_source):
    store, run, _ = native_source
    first = service.record_verified_run_feedback(run_id=run.run_id, user_id=run.user_id)
    assert first["replanning_experiences"] == first["replanning_inserted"] == 1
    assert not service.record_verified_run_feedback(run_id=run.run_id, user_id=run.user_id)[
        "replanning_inserted"
    ]
    samples = store.replanning_samples(first["scope"])
    assert len(samples) == 1
    sample = samples[0]
    experience = sample["extra"]["replanning_experience"]
    original = run.metadata["replanning_decisions"][0]
    assert sample["features"] == original["features"]
    assert experience["decision"]["before_state_sha256"] == original["before_state_sha256"]
    assert experience["root_outcome"]["status"] == "unknown"
    assert experience["local_outcome"]["success"] is None
    assert sample["reward"] is sample["success"] is experience["behavior_probability"] is None
    assert not sample["eligible"] and not experience["training_eligible"]
    assert (
        len(service.verify_replanning_sources(scope=first["scope"], event_ids=[sample["event_id"]]))
        == 1
    )
    consumer.consume_learning_feedback(update_threshold=1)
    reopened = storage.LearningStore(store._factory).state(first["scope"])
    assert len(reopened["replanning_window"]) == 1
    assert not reopened["window"] and not reopened["holdout"] and not reopened.get("candidate")
    assert (
        consumer.consume_learning_feedback(update_threshold=1)["replanning_training"]["reason"]
        == "independent_local_action_attribution_unavailable"
    )
    assert (
        service.recall_replanning_experiences(
            user_id=run.user_id,
            tenant_id=original["tenant_id"],
            mod_id=original["mod_id"],
            allowed_actions={"sales.query"},
        )
        == []
    )


def test_legacy_acknowledged_feedback_recovers_missing_events_once(native_source):
    store, run, factory = native_source
    feedback = service.record_verified_run_feedback(run_id=run.run_id, user_id=run.user_id)
    (sample,) = store.replanning_samples(feedback["scope"])
    ids = {sample["event_id"], feedback["event_id"]}
    with factory.begin() as db:
        # Retain the two exact legacy keys and the old source ACK, but no projections.
        events = db.query(NeuroEventLog).filter(NeuroEventLog.correlation_id.in_(ids))
        assert events.delete(synchronize_session=False) == 2
        keys = db.query(TaskLifecycleIdempotency).filter(
            TaskLifecycleIdempotency.module == storage.MODULE,
            TaskLifecycleIdempotency.idem_key.in_(ids),
        )
        assert keys.count() == 2
        ack = (
            db.query(TaskLifecycleIdempotency)
            .filter_by(tenant_id=run.user_id, idem_key=run.run_id, task_id=run.run_id)
            .one()
        )
        ack.module = storage.SOURCE_MODULE
        postgres = db.get_bind().dialect.name == "postgresql"
    if postgres:
        # The ordinary bounded reconciler must pick up this previously acknowledged run.
        assert service.reconcile_verified_run_feedback(limit=1)["observed"] == 1
    else:
        service.record_verified_run_feedback(run_id=run.run_id, user_id=run.user_id)
    assert service.reconcile_verified_run_feedback(limit=1)["observed"] == 0
    assert not service.record_verified_run_feedback(run_id=run.run_id, user_id=run.user_id)[
        "replanning_inserted"
    ]
    with factory() as db:
        readback = list(
            db.scalars(select(NeuroEventLog).where(NeuroEventLog.correlation_id.in_(ids)))
        )
        assert len(readback) == 2 and {event.correlation_id for event in readback} == ids
        assert all(json.loads(event.payload)["trace_id"] == run.run_id for event in readback)
    (restored,) = store.replanning_samples(feedback["scope"])
    assert restored["event_id"] == sample["event_id"] and not restored["eligible"]


def test_conditional_verified_root_advice_remains_uncredited_scoped_and_revocable(
    native_source, monkeypatch
):
    store, run, _ = native_source
    actual = service._independent_run_outcome(run)
    monkeypatch.setattr(service, "_independent_run_outcome", lambda _: {**actual, "verified": True})
    result = service.record_verified_run_feedback(run_id=run.run_id, user_id=run.user_id)
    sample = store.replanning_samples(result["scope"])[0]
    decision = sample["extra"]["replanning_experience"]["decision"]
    identity = {key: decision[key] for key in ("user_id", "tenant_id", "mod_id")}
    kwargs = {**identity, "allowed_actions": {"sales.query"}}
    advice = service.recall_replanning_experiences(**kwargs)
    assert len(advice) == 1 and advice[0]["root_outcome"]["success"] is True
    assert advice[0]["local_outcome"]["success"] is None
    assert advice[0]["conflict_outcome_scope"] == "root_outcome"
    assert advice[0]["planning_use"] == "historical_context_only"
    assert not advice[0]["permission_granted"] and not advice[0]["training_eligible"]
    assert not service.recall_replanning_experiences(**{**kwargs, "allowed_actions": set()})
    assert not service.recall_replanning_experiences(**{**kwargs, "tenant_id": "other"})
    assert not service.revoke_learning_evidence(
        identity={**identity, "user_id": "other"},
        event_id=sample["event_id"],
        reason="wrong source",
    )["ok"]
    assert service.revoke_learning_evidence(
        identity=identity, event_id=sample["event_id"], reason="owner withdrew evidence"
    )["inserted"]
    assert not service.revoke_learning_evidence(
        identity=identity, event_id=sample["event_id"], reason="owner withdrew evidence"
    )["inserted"]
    assert not service.recall_replanning_experiences(**kwargs)
    assert not service.verify_replanning_sources(
        scope=result["scope"], event_ids=[sample["event_id"]]
    )


def test_late_unknown_removes_old_labels_and_invalidates_candidate_lineage(ledger, monkeypatch):
    store, factory = ledger
    run = verified_run(monkeypatch)
    bind_decision(store, run)
    save_run(factory, run)
    result = service.record_verified_run_feedback(run_id=run.run_id, user_id=run.user_id)
    sample = rows(factory)[-1]
    token, state = store.claim(result["scope"])
    artifact = {
        "version": "old",
        "stage": "full",
        "source_manifest": [{"event_id": sample["event_id"]}],
    }
    state.update(
        window=[sample],
        holdout=[sample],
        shadow_window=[sample],
        monitor_window=[sample],
        active_policy=artifact,
        candidate=copy.deepcopy(artifact),
        mode="full",
        canary_ratio=1.0,
        replanning_evolution={
            "stage": "candidate_for_review",
            "source_manifest": [{"event_id": sample["event_id"]}],
            "result": {"historical_report": "preserved"},
        },
    )
    store.checkpoint(result["scope"], token, state, release=True)
    run.final_output = {"success": False, "status": "unknown"}
    run.updated_at = "2099-01-01T00:00:00+00:00"
    save_run(factory, run)
    service.record_verified_run_feedback(run_id=run.run_id, user_id=run.user_id)
    consumer.consume_learning_feedback(update_threshold=1)
    current = store.state(result["scope"])
    assert not any(current[key] for key in ("window", "holdout", "shadow_window", "monitor_window"))
    assert current["candidate"]["stage"] == "invalidated" and current["active_policy"] is None
    assert current["mode"] == "shadow" and current["outcome_counts"]["unknown"] == 1
    assert current["last_rollback"]["reason"] == "source_evidence_revoked_or_changed"
    assert current["replanning_evolution"]["stage"] == "invalidated"
    assert current["replanning_evolution"]["result"] == {"historical_report": "preserved"}


def test_rehashed_cross_tenant_projection_cannot_acquire_source_authority(ledger, monkeypatch):
    store, factory = ledger
    run = verified_run(monkeypatch)
    bind_decision(store, run)
    save_run(factory, run)
    result = service.record_verified_run_feedback(run_id=run.run_id, user_id=run.user_id)
    with factory.begin() as db:
        record = db.scalar(
            select(NeuroEventLog).where(NeuroEventLog.correlation_id == result["event_id"])
        )
        forged = json.loads(record.payload)
        forged["extra"].update(tenant_id="other-tenant", mod_id="other-mod")
        forged["scope"] = storage.scope_for(forged["extra"])
        forged["event_id"] = storage.digest(
            {key: value for key, value in forged.items() if key not in {"ts", "event_id"}}
        )
        record.payload = storage.canonical(forged)
        record.source, record.correlation_id = forged["scope"], forged["event_id"]
    rejected = store.refresh_samples(forged["scope"], [{"event_id": forged["event_id"]}])[0]
    assert not rejected["eligible"] and rejected["source_validation"]["status"] == "INVALID"


def test_revocation_survives_later_readback_and_cannot_reappear_as_new_event(ledger, monkeypatch):
    store, factory = ledger
    run = verified_run(monkeypatch)
    bind_decision(store, run)
    save_run(factory, run)
    first = service.record_verified_run_feedback(run_id=run.run_id, user_id=run.user_id)
    identity = {"user_id": run.user_id, "tenant_id": "7", "mod_id": ""}
    service.revoke_learning_evidence(
        identity=identity, event_id=first["event_id"], reason="incorrect source"
    )
    run.updated_at = "2099-01-01T00:00:00+00:00"
    run.metadata["display_note"] = "changed after withdrawal"
    save_run(factory, run)
    second = service.record_verified_run_feedback(run_id=run.run_id, user_id=run.user_id)
    assert second["event_id"] != first["event_id"]
    current = store.refresh_samples(first["scope"], [{"event_id": second["event_id"]}])[0]
    assert not current["eligible"] and current["source_validation"]["reason"] == "source_revoked"
    consumer.consume_learning_feedback(update_threshold=1)
    assert not store.state(first["scope"])["window"]
    counts = store.state(first["scope"])["outcome_counts"]
    assert counts["unknown"] == counts["withdrawn_evidence"] == counts["window_tasks"] == 1
    assert counts["verified_success"] == 0


def test_sql_root_pin_is_shared_by_retries_and_not_redrawn_by_release(ledger, monkeypatch):
    store, factory = ledger
    run = verified_run(monkeypatch)
    run.status = "running"
    save_run(factory, run)
    identity = {
        "run_id": run.run_id,
        "user_id": run.user_id,
        "tenant_id": "7",
        "mod_id": "",
        "root_run_id": "caller-forgery",
    }
    release = {
        "mode": "canary",
        "canary_ratio": 0.5,
        "release_epoch": "one",
        "pinned_policy": {"policy_version": "v1", "weights_sha256": "a" * 64},
    }
    with ThreadPoolExecutor(max_workers=3) as pool:
        pins = list(
            pool.map(
                lambda _: service.pin_routing_release(identity=identity, release=release), range(6)
            )
        )
    assert all(pin == pins[0] for pin in pins)
    assert pins[0]["root_run_id"] == "root-original"
    assert pins[0]["assigned_to_policy"] is (pins[0]["cohort_value"] < 0.5)
    child = copy.deepcopy(run)
    child.run_id = "root-sibling"
    save_run(factory, child)
    second = service.pin_routing_release(
        identity={**identity, "run_id": child.run_id}, release={"mode": "full", "canary_ratio": 1.0}
    )
    assert second == pins[0]
    assert (
        service.pin_routing_release(identity={**identity, "user_id": "foreign"}, release=release)
        is None
    )


def test_user_assertion_has_no_business_reward(ledger):
    from app.domain.neuro.evolution.learning_feedback import FeedbackEvent, record_learning_feedback

    _, factory = ledger
    result = record_learning_feedback(
        FeedbackEvent(kind="task_outcome", success=True, confidence=1.0)
    )
    assert result["reward"] is None
    sample = rows(factory)[-1]
    assert sample["reward"] is sample["success"] is None and not sample["eligible"]
    assert sample["extra"]["reported_success"] is True


def test_ips_diagnostics_report_actual_effective_support():
    from app.neuro_bus.routing import policy_nn
    from tests.test_neuro_bus.test_learning_sql_recovery import observation

    if policy_nn.torch is None:
        pytest.skip("requires real Torch")
    torch = policy_nn.torch
    model = policy_nn.RoutingMLP()
    with torch.no_grad():
        for parameter in model.parameters():
            parameter.zero_()
    data = [observation(i, behavior_probabilities=[0.1, 0.2, 0.7]) for i in range(25)]
    data[0]["action"] = "reflex"
    report = consumer._ips_diagnostics(model, data)
    assert report["matched"] == report["effective_sample_size"] == 1
    assert report["max_weight"] == 10
    with torch.no_grad():
        next(model.parameters()).fill_(float("nan"))
    assert consumer._metric(model, data) is None


@pytest.mark.parametrize(
    "task",
    [
        {"task_id": "task-original"},
        {"task_id": "task-original", "root_run_id": " "},
        {"task_id": "task-original", "root_run_id": True},
        {"root_run_id": "root-original"},
        None,
    ],
)
def test_missing_frozen_task_identity_blocks_feedback_without_rewriting_source(
    ledger, monkeypatch, task
):
    _, factory = ledger
    run = verified_run(monkeypatch)
    run.metadata.update(runtime_type="xiaox", task_context=task)
    save_run(factory, run)
    before = storage.canonical(run.to_dict())
    result = service.record_verified_run_feedback(run_id=run.run_id, user_id=run.user_id)
    assert result == {
        "ok": False,
        "inserted": False,
        "eligible": False,
        "reason": "source_task_identity_unavailable",
    }
    assert not rows(factory)
    recovered = service.reconcile_verified_run_feedback()
    assert recovered["source_errors"] == 1 and recovered["acknowledged"] == 0
    assert service.reconcile_verified_run_feedback()["observed"] == 0
    with factory() as db:
        source = db.get(AgentRunRecord, run.run_id)
        assert source.status == "completed" and source.payload_json == before
        assert (
            db.get(TaskLifecycleIdempotency, (storage.SOURCE_MODULE, run.user_id, run.run_id))
            is None
        )


def test_missing_frozen_root_cannot_create_routing_assignment_or_decision(ledger, monkeypatch):
    from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run
    from app.neuro_bus.routing.features import build_routing_features

    _, factory = ledger
    run = verified_run(monkeypatch)
    run.status, run.metadata["runtime_type"] = "running", "xiaox"
    run.metadata["task_context"].pop("root_run_id")
    save_run(factory, run)
    identity = {
        "run_id": run.run_id,
        "user_id": run.user_id,
        "tenant_id": tenant_id_of_run(run),
        "mod_id": mod_id_of_run(run),
        "root_run_id": "caller-root-is-not-authority",
    }
    assert (
        service.pin_routing_release(
            identity=identity,
            release={
                "mode": "canary",
                "canary_ratio": 1.0,
                "pinned_policy": {"policy_version": "approved", "weights_sha256": "a" * 64},
            },
        )
        is None
    )
    assert (
        service.record_routing_decision_for_run(
            identity=identity,
            text=run.message,
            processor="conscious",
            features=build_routing_features(run.message),
            policy={"policy_version": "approved", "behavior_probabilities": [0.0, 0.0, 1.0]},
        )
        is None
    )
    assert not rows(factory)
    with factory() as db:
        assert db.scalar(select(func.count()).select_from(TaskLifecycleRecord)) == 0


@pytest.mark.parametrize("missing", ["model_request", "model_call", "freeze_event", "receipt"])
def test_native_cached_windows_revalidate_original_inventory_and_receipts(
    ledger, verifier, missing
):
    store, factory = ledger
    run = complete_native_source(store, verifier)
    save_run(factory, run)
    learned = service.record_verified_run_feedback(run_id=run.run_id, user_id=run.user_id)
    sample = rows(factory)[-1]
    assert learned["eligible"] and service.revalidate_learning_sample(sample, store=store)
    if missing == "model_request":
        run.metadata["xiaox_runtime"]["model_requests"].pop("fixture_inventory_extract")
    elif missing == "model_call":
        run.llm_calls[:] = [
            call for call in run.llm_calls if call.call_id != "fixture_inventory_extract"
        ]
    elif missing == "freeze_event":
        run.events[:] = [
            event for event in run.events if event.event_type != "runtime.goal.inventory.frozen"
        ]
    else:
        run.metadata["xiaox_runtime"]["calls"]["call-first"]["receipt"]["verified"] = False
    save_run(factory, run)
    # Even a privileged rewrite of self-computed hashes cannot replace missing
    # original proof. No live append API grants this corrupted event eligibility.
    sample["extra"]["source_payload_sha256"] = storage.digest(run.to_dict())
    sample["event_id"] = storage.digest(
        {key: value for key, value in sample.items() if key not in {"sequence", "ts", "event_id"}}
    )
    with factory.begin() as db:
        event = db.get(NeuroEventLog, sample["sequence"])
        event.correlation_id = sample["event_id"]
        event.payload = storage.canonical(
            {key: value for key, value in sample.items() if key != "sequence"}
        )
    token, state = store.claim(learned["scope"])
    state.update(
        offset=sample["sequence"],
        evaluation_offset=sample["sequence"],
        **{key: [sample] for key in ("window", "holdout", "shadow_window", "monitor_window")},
    )
    store.checkpoint(learned["scope"], token, state, release=True)
    assert sample["extra"]["original_goal_coverage_status"] == "PASS"
    assert not service.revalidate_learning_sample(sample, store=store)
    assert not consumer.consume_learning_feedback(update_threshold=1)["updated"]
    restored = store.state(learned["scope"])
    assert all(
        not restored[key] for key in ("window", "holdout", "shadow_window", "monitor_window")
    )
    assert not restored.get("candidate")

    # Existing candidates must lose both training and evaluation authority when
    # the same original proof disappears, even after their windows were consumed.
    token, state = store.claim(learned["scope"])
    state.update(
        candidate={
            "version": "training-source",
            "stage": "shadow",
            "source_manifest": [{"event_id": sample["event_id"]}],
        },
        active_policy={
            "version": "evaluation-source",
            "evaluation_source_manifest": [{"event_id": sample["event_id"]}],
        },
        mode="full",
        canary_ratio=1.0,
    )
    store.checkpoint(learned["scope"], token, state, release=True)
    assert not consumer.consume_learning_feedback(update_threshold=1)["updated"]
    restored = store.state(learned["scope"])
    assert restored["candidate"]["version"] == "training-source"
    assert restored["candidate"]["stage"] == "invalidated"
    assert restored["candidate"]["lineage_status"] == "INVALID"
    assert restored["active_policy"] is None and restored["mode"] == "shadow"
    assert restored["last_rollback"]["version"] == "evaluation-source"
