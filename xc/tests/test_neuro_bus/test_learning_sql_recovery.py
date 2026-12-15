"""Durable feedback uses real SQL and original bound Agent receipts."""

from __future__ import annotations

import copy
import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.orm import sessionmaker

from app.application import neuro_learning as service
from app.db.models.agent import AgentRunRecord
from app.db.models.neuro_event_log import NeuroEventLog
from app.db.models.task_lifecycle import TaskLifecycleIdempotency, TaskLifecycleRecord
from app.infrastructure import neuro_learning as storage
from app.neuro_bus.routing import learning_consumer as consumer
from tests.fixtures.task_admission import admission_sessions as admission_sessions
from tests.fixtures.xiaox_goal_review import goal, response, review
from tests.fixtures.xiaox_goal_review import verifier as verifier
from tests.test_application.test_verified_result_feedback import verified_run


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'learning.sqlite3'}", connect_args={"timeout": 20}
    )
    for model in (AgentRunRecord, NeuroEventLog, TaskLifecycleIdempotency, TaskLifecycleRecord):
        model.__table__.create(engine)
    factory = sessionmaker(engine)
    store = storage.LearningStore(factory)
    for module in (storage, service, consumer):
        monkeypatch.setattr(module, "get_learning_store", lambda: storage.LearningStore(factory))
    monkeypatch.setenv("XCAGI_ROUTING_POLICIES_DIR", str(tmp_path / "policies"))
    yield store, factory
    engine.dispose()


def save_run(factory, run):
    with factory.begin() as db:
        db.merge(
            AgentRunRecord(
                run_id=run.run_id,
                user_id=run.user_id,
                status=run.status,
                message=run.message,
                payload_json=storage.canonical(run.to_dict()),
                created_at=run.created_at,
                updated_at=run.updated_at,
            )
        )


def bind_decision(store, run, *, repository=None):
    from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run
    from app.neuro_bus.routing.features import build_routing_features

    pending = copy.deepcopy(run)
    pending.status = "running"
    if repository is None:
        save_run(store._factory, pending)
    else:
        repository.save(pending)
    result = service.record_routing_decision_for_run(
        identity={
            "run_id": run.run_id,
            "user_id": run.user_id,
            "tenant_id": tenant_id_of_run(run),
            "mod_id": mod_id_of_run(run),
        },
        text=run.message,
        processor="conscious",
        features=build_routing_features(run.message),
        policy={"policy_version": "fixture-baseline", "behavior_probabilities": [0.0, 0.0, 1.0]},
    )
    run.metadata["routing_decision"] = {
        "event_id": result["event_id"],
        "processor": "conscious",
        "policy_version": "fixture-baseline",
    }


def rows(factory):
    with factory() as db:
        return [
            dict(json.loads(row.payload), sequence=row.id)
            for row in db.scalars(
                select(NeuroEventLog)
                .where(NeuroEventLog.event_type == storage.EVENT_TYPE)
                .order_by(NeuroEventLog.id)
            )
        ]


def observation(index=0, **extra):
    return {
        "trace_id": f"trace-{index}",
        "features": [0.1] * 16,
        "action": "conscious",
        "reward": 1.0,
        "success": True,
        "outcome": "feedback:task_outcome",
        "extra": {
            "tenant_id": "7",
            "user_id": "owner",
            "mod_id": "a",
            "task_id": f"task-{index}",
            "root_run_id": f"root-{index}",
            "behavior_probabilities": [0.0, 0.0, 1.0],
            **extra,
        },
    }


def seed_attested(store, count=160, start=0):
    for i in range(start, start + count):
        with store.transaction() as db:
            store.append(observation(i), session=db, attested=True)
    return storage.scope_for(observation()["extra"])


def test_untrusted_success_and_shadow_cannot_become_labels(ledger):
    store, factory = ledger
    raw = observation(independent=True, evidence_sha256="a" * 64)
    first = store.append(raw)
    second = storage.LearningStore(store._factory).append(raw)
    assert first["inserted"] is True and second["inserted"] is False
    assert rows(factory)[0]["eligible"] is False
    assert not store.scopes()


def test_parallel_repeat_commits_once(ledger):
    store, factory = ledger
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(
            pool.map(lambda _: storage.LearningStore(factory).append(observation()), range(8))
        )
    assert sum(result["inserted"] for result in results) == 1
    assert len(rows(factory)) == 1


def test_verified_feedback_reloads_owner_receipt_and_reopens(ledger, monkeypatch):
    store, factory = ledger
    run = verified_run(monkeypatch)
    bind_decision(store, run)
    save_run(factory, run)
    assert (
        service.record_verified_run_feedback(run_id=run.run_id, user_id="outsider")["reason"]
        == "source_not_found"
    )
    result = service.record_verified_run_feedback(run_id=run.run_id, user_id=run.user_id)
    assert result["eligible"] is True
    sample = rows(factory)[-1]
    assert len(sample["features"]) == 16
    assert sample["success"] is True and sample["reward"] == 1.0
    assert sample["extra"]["task_id"] == "task-original"
    assert sample["extra"]["tenant_id"] == "7"
    assert len(sample["extra"]["evidence_sha256"]) == 64
    assert not service.record_verified_run_feedback(run_id=run.run_id, user_id=run.user_id)[
        "inserted"
    ]
    assert (
        storage.LearningStore(factory).samples(result["scope"], 0)[-1]["event_id"]
        == result["event_id"]
    )


@pytest.mark.parametrize("original_root", [None, "original-parent-root"])
@pytest.mark.parametrize("view_version", [1, "legacy"])
def test_legacy_task_feedback_uses_existing_task_identity_without_rewriting_run(
    ledger, monkeypatch, original_root, view_version
):
    store, factory = ledger
    run = verified_run(monkeypatch)
    run.metadata.setdefault("runtime_context", {})["task_model_version"] = view_version
    run.metadata["task_context"].pop("root_run_id", None)
    if original_root is not None:
        run.metadata["task_context"]["root_run_id"] = original_root
    bind_decision(store, run)
    save_run(factory, run)
    with factory() as db:
        original = db.get(AgentRunRecord, run.run_id).payload_json
    result = service.record_verified_run_feedback(run_id=run.run_id, user_id=run.user_id)
    assert result["eligible"] is True
    sample = rows(factory)[-1]
    assert sample["extra"]["task_id"] == "task-original"
    assert sample["extra"]["root_run_id"] == (original_root or run.run_id)
    assert not service.record_verified_run_feedback(run_id=run.run_id, user_id=run.user_id)[
        "inserted"
    ]
    with factory() as db:
        assert db.get(AgentRunRecord, run.run_id).payload_json == original
    assert run.message not in json.dumps(sample)


@pytest.mark.parametrize("status", ["failed", "unknown", "running", "timed_out"])
def test_unknown_side_effect_never_becomes_negative_label(ledger, monkeypatch, status):
    _, factory = ledger
    run = verified_run(monkeypatch)
    run.status = status
    run.tool_calls[0].status, run.tool_calls[0].error = "failed", "connection dropped"
    run.tool_calls[0].output = {"success": False, "status": "unknown"}
    save_run(factory, run)
    result = service.record_verified_run_feedback(run_id=run.run_id, user_id=run.user_id)
    assert result.get("eligible") is not True
    assert all(row["reward"] is None and row["success"] is None for row in rows(factory))


@pytest.mark.parametrize("status", ["completed", "succeeded"])
def test_changed_bound_evidence_is_not_a_positive_label(ledger, monkeypatch, status):
    _, factory = ledger
    run = verified_run(monkeypatch)
    run.status = status
    run.tool_calls[0].metadata["verification"]["checks"][0]["evidence"]["row_id"] = 99
    save_run(factory, run)
    assert not service.record_verified_run_feedback(run_id=run.run_id, user_id=run.user_id)[
        "eligible"
    ]


@pytest.mark.parametrize(
    "scope", ["external_tool_receipt", "task_admission", "super_employee_outbox"]
)
def test_limited_completion_keeps_source_ack_without_a_business_label(ledger, monkeypatch, scope):
    from app.application.agent_orchestrator.result_verification import verify_step_result
    from tests.fixtures.result_verification import _passed

    store, factory = ledger
    run = verified_run(monkeypatch)
    # A synthetic verifier report exercises the real SQL learning consumer.
    # It proves neither a production external action nor its business result.
    limited = _passed()
    if scope == "super_employee_outbox":
        limited["checks"][0]["source"] = scope
    else:
        limited["checks"][0]["evidence"]["completion_scope"] = scope
    monkeypatch.setattr(
        "app.application.agent_orchestrator.verification_readback.verify_independent_result",
        lambda **_: copy.deepcopy(limited),
    )
    assert (
        verify_step_result(
            run=run,
            step=run.steps[0],
            call=run.tool_calls[0],
            context=run.metadata["runtime_context"],
        )["accepted"]
        is True
    )
    bind_decision(store, run)
    save_run(factory, run)
    result = service.record_verified_run_feedback(run_id=run.run_id, user_id=run.user_id)
    assert result["eligible"] is False
    assert result["reason"] == "independent_result_unavailable"
    sample = rows(factory)[-1]
    assert sample["reward"] is sample["success"] is None
    assert sample["extra"]["independent"] is False
    assert sample["extra"]["routing_attribution"] == "verified"
    assert not service.record_verified_run_feedback(run_id=run.run_id, user_id=run.user_id)[
        "inserted"
    ]
    with factory() as db:
        assert db.get(AgentRunRecord, run.run_id).status == "completed"
        assert (
            db.scalar(
                select(func.count())
                .select_from(TaskLifecycleIdempotency)
                .where(
                    TaskLifecycleIdempotency.module == storage.SOURCE_MODULE,
                    TaskLifecycleIdempotency.tenant_id == run.user_id,
                    TaskLifecycleIdempotency.idem_key == run.run_id,
                )
            )
            == 1
        )


@pytest.mark.parametrize("status", ["completed", "succeeded"])
def test_native_trace_self_report_cannot_bypass_independent_readback(ledger, monkeypatch, status):
    from app.application.agent_orchestrator.trace_observation import grade_trace

    store, factory = ledger
    run = verified_run(monkeypatch)
    run.status, run.intent = status, "xiaox.runtime"
    run.metadata["trace_quality"] = {"status": "PASS", "sha256": "f" * 64}
    bind_decision(store, run)
    save_run(factory, run)
    assert grade_trace(run)["status"] != "PASS"
    result = service.record_verified_run_feedback(run_id=run.run_id, user_id=run.user_id)
    assert result["eligible"] is False
    assert rows(factory)[-1]["success"] is None


@pytest.mark.parametrize("status", ["completed", "succeeded"])
def test_native_goal_and_original_routing_are_verified_on_the_same_sql_snapshot(
    ledger, verifier, status
):
    from app.application.agent_orchestrator.trace_observation import freeze_trace_rules, grade_trace

    store, factory = ledger
    run = verifier.run
    run.intent = "xiaox.runtime"
    bind_decision(store, run)
    freeze_trace_rules(run)
    run.add_event("run.started")
    verifier.replies = [response(review(goal(), goal("再查询second", goal_id="second")))]
    report = verifier.verify()
    run.metadata["runtime_goal_verification"] = report
    run.metadata["xiaox_runtime"]["calls"] = {row["call_id"]: row for row in verifier.rows}
    _, result = verifier.classify(report)
    run.status = status
    run.final_output["xiaox_result"] = result
    run.add_event("run.completed")
    run.metadata["trace_quality"] = grade_trace(run)
    assert run.metadata["trace_quality"]["status"] == "PASS"
    save_run(factory, run)
    learned = service.record_verified_run_feedback(run_id=run.run_id, user_id=run.user_id)
    assert learned["eligible"] and learned["inserted"]
    sample = storage.LearningStore(factory).samples(learned["scope"], 0)[-1]
    assert sample["extra"]["trace_quality_sha256"] == grade_trace(run)["sha256"]
    assert sample["extra"]["routing_attribution"] == "verified"
    assert sample["sla_hit"] is None
    assert not service.record_verified_run_feedback(run_id=run.run_id, user_id=run.user_id)[
        "inserted"
    ]
    # Keep the old cached PASS but change its original receipt. Reopening SQL
    # must re-evaluate the actual source, never trust that cached diagnostic.
    run.metadata["xiaox_runtime"]["calls"]["call-first"]["receipt"]["verified"] = False
    save_run(factory, run)
    assert not service.record_verified_run_feedback(run_id=run.run_id, user_id=run.user_id)[
        "eligible"
    ]
    assert rows(factory)[-1]["extra"]["trace_quality_status"] == "BLOCKED"
    assert rows(factory)[-1]["success"] is None


@pytest.mark.parametrize("status", ["completed", "succeeded"])
def test_canonical_success_saved_by_real_repository_is_recovered_once(ledger, monkeypatch, status):
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository

    store, factory = ledger
    repository = SQLAlchemyAgentRunRepository(session_factory=factory)
    run = verified_run(monkeypatch)
    bind_decision(store, run, repository=repository)
    run.status = status
    committed = repository.save(run)
    assert committed.status == status
    assert service.reconcile_verified_run_feedback()["eligible"] == 1
    sample = rows(factory)[-1]
    assert sample["success"] is True and sample["reward"] == 1.0
    assert sample["extra"]["run_id"] == committed.run_id
    assert sample["extra"]["user_id"] == committed.user_id
    assert sample["extra"]["task_id"] == "task-original"
    assert sample["extra"]["tenant_id"] == "7"
    assert sample["scope"] == storage.scope_for(sample["extra"])
    assert service.reconcile_verified_run_feedback()["observed"] == 0


def complete_native_source(store, verifier, status="completed"):
    from app.application.agent_orchestrator.decomposition_quality import freeze_decomposition_rules
    from app.application.agent_orchestrator.trace_observation import (
        freeze_trace_rules,
        grade_trace,
        inspect_observation,
    )

    run = verifier.run
    run.intent = "xiaox.runtime"
    bind_decision(store, run)
    assert inspect_observation(run)["status"] == "PASS"
    freeze_trace_rules(run)
    assert freeze_decomposition_rules(run).get("sha256")
    run.add_event("run.started")
    verifier.replies = [response(review(goal(), goal("再查询second", goal_id="second")))]
    report = verifier.verify()
    run.metadata["runtime_goal_verification"] = report
    run.metadata["xiaox_runtime"]["calls"] = {row["call_id"]: row for row in verifier.rows}
    _, result = verifier.classify(report)
    run.status = status
    run.final_output["xiaox_result"] = result
    run.add_event("run.completed")
    run.metadata["trace_quality"] = grade_trace(run)
    assert run.metadata["trace_quality"]["status"] == "PASS"
    return run


@pytest.mark.parametrize("status", ["unknown", "timed_out"])
def test_real_writer_uncertain_outcome_never_teaches_a_negative(ledger, monkeypatch, status):
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository

    store, factory = ledger
    repository = SQLAlchemyAgentRunRepository(session_factory=factory)
    run = verified_run(monkeypatch)
    bind_decision(store, run, repository=repository)
    run.status, run.error = status, "worker connection lost after an earlier verified action"
    committed = repository.save(run)
    assert committed.status == status
    if status == "unknown":
        late = copy.deepcopy(committed)
        late.status = "failed"
        assert repository.save(late).status == "unknown"
    result = service.reconcile_verified_run_feedback()
    assert result["observed"] == (1 if status == "timed_out" else 0)
    assert result["eligible"] == 0
    samples = [row for row in rows(factory) if row["outcome"] == "feedback:task_outcome"]
    assert len(samples) == (1 if status == "timed_out" else 0)
    assert all(
        row["success"] is None and row["reward"] is None and not row["eligible"] for row in samples
    )


def test_sample_and_source_ack_rollback_together(ledger, monkeypatch):
    store, factory = ledger
    run = verified_run(monkeypatch)
    bind_decision(store, run)
    save_run(factory, run)

    def fail_commit(session):
        raise OSError("database unavailable before commit")

    event.listen(factory, "before_commit", fail_commit)
    with pytest.raises(OSError):
        service.record_verified_run_feedback(run_id=run.run_id, user_id=run.user_id)
    event.remove(factory, "before_commit", fail_commit)
    assert len(rows(factory)) == 1  # The earlier routing decision is still intact.
    with factory() as db:
        assert (
            db.scalar(
                select(func.count())
                .select_from(TaskLifecycleIdempotency)
                .where(TaskLifecycleIdempotency.module == storage.SOURCE_MODULE)
            )
            == 0
        )
    assert service.reconcile_verified_run_feedback()["eligible"] == 1
    assert service.reconcile_verified_run_feedback()["observed"] == 0


def test_recovery_scans_past_already_acknowledged_terminals(ledger, monkeypatch):
    _, factory = ledger
    run = verified_run(monkeypatch)
    for i in range(7):
        current = copy.deepcopy(run)
        current.run_id = f"run-{i}"
        # Changed identity invalidates verification: records remain observations.
        save_run(factory, current)
    assert [service.reconcile_verified_run_feedback(limit=3)["observed"] for _ in range(4)] == [
        3,
        3,
        1,
        0,
    ]


def test_legacy_partial_line_rotation_and_sql_commit(ledger, tmp_path):
    _, factory = ledger
    path = tmp_path / "routing.jsonl"
    first, second = observation(1), observation(2)
    raw_first, raw_second = storage.canonical(first), storage.canonical(second)
    path.write_text(raw_first + "\n" + raw_second[:30])
    result = service.migrate_legacy_feedback(path)
    assert result["pending"] and result["offset"] == len(raw_first.encode()) + 1
    path.write_text(raw_first + "\n" + raw_second + "\n")
    assert service.migrate_legacy_feedback(path)["imported"] == 1
    assert all(not row["eligible"] for row in rows(factory))
    path.write_text(storage.canonical(observation(10000)) + "\n" + raw_second + "\n")
    result = service.migrate_legacy_feedback(path)
    assert result["resynchronized"] and result["imported"] == 1
    assert len(rows(factory)) == 3


def test_window_survives_small_batches_restart_and_training_failure(ledger, monkeypatch):
    store, factory = ledger
    scope = seed_attested(store)
    monkeypatch.setattr("app.neuro_bus.routing.online_learner.torch", None)
    result = consumer.consume_learning_feedback(window_size=200, update_threshold=3)
    assert result["scopes"][0]["reason"] == "torch_unavailable"
    before = storage.LearningStore(factory).state(scope)
    assert len(before["window"]) >= 3 and len(before["holdout"]) >= consumer.MIN_EVALUATION
    assert not before.get("active_policy")
    result = consumer.consume_learning_feedback(window_size=200, update_threshold=3)
    after = storage.LearningStore(factory).state(scope)
    assert after["offset"] == before["offset"]
    assert after["window"] == before["window"]
    assert result["backlog"] == 0
    assert not result["updated"]


def test_lease_fencing_and_tenant_windows(ledger):
    store, _ = ledger
    scope = seed_attested(store, 3)
    other = observation(9, tenant_id="8")
    with store.transaction() as db:
        other_scope = store.append(other, session=db, attested=True)["scope"]
    assert scope != other_scope
    token, state = store.claim(scope)
    assert store.claim(scope) is None
    assert store.claim(other_scope) is not None
    with pytest.raises(ValueError, match="lease changed"):
        store.checkpoint(scope, "wrong-owner", {"offset": 999})
    state["window"] = [observation()]
    store.checkpoint(scope, token, state, release=True)
    new_token, new_state = store.claim(scope)
    with pytest.raises(ValueError, match="lease changed"):
        store.checkpoint(scope, token, {"offset": 999})
    assert new_token != token and new_state["window"] == [observation()]
    assert store.state(other_scope).get("window") is None


@pytest.mark.parametrize("claimed_approval", [False, True])
def test_offline_candidate_keeps_disjoint_evidence_without_release_authority(
    ledger, monkeypatch, claimed_approval
):
    store, _ = ledger
    scope = seed_attested(store)
    seen = {}

    def train(learner, *, scope, version):
        seen["training"] = len(learner._window)
        learner.last_candidate = {
            "scope": scope,
            "version": version,
            "sha256": "a" * 64,
            "stage": "shadow",
        }
        return version

    def evaluate(scope, candidate, rows, baseline=None):
        return {
            "count": len(rows),
            "candidate": 1.0,
            "baseline": 0.0,
            "supported": True,
            "improvement_lower_bound": 0.2,
            "task_ids": [consumer._task_identity(row) for row in rows],
            "evidence_sha256": "b" * 64,
        }

    monkeypatch.setattr(consumer.OnlineLearner, "update_policy", train)
    monkeypatch.setattr(consumer, "_evaluate", evaluate)
    result = consumer.consume_learning_feedback(window_size=200, update_threshold=3)
    state = store.state(scope)
    assert result["updated"] and seen["training"] > 0
    candidate = state["candidate"]
    assert candidate["stage"] == "shadow"
    assert candidate["acceptance"] == "BLOCKED"
    assert not state.get("active_policy")
    assert not set(candidate["training_task_ids"]) & set(candidate["holdout"]["task_ids"])
    # Reprocessing old evidence cannot promote a candidate.
    consumer.consume_learning_feedback(window_size=200, update_threshold=3)
    assert not store.state(scope).get("active_policy")
    if claimed_approval:
        token, state = store.claim(scope)
        state["candidate"].update(acceptance="PASS", approved=True)
        store.checkpoint(scope, token, state, release=True)
    seed_attested(store, 30, start=1000)
    result = consumer.consume_learning_feedback(window_size=200, update_threshold=3)
    reopened = storage.LearningStore(store._factory).state(scope)
    assert consumer._improved(reopened["candidate"]["shadow"])
    assert reopened["candidate"]["stage"] == "shadow"
    assert reopened["candidate"]["acceptance"] == "BLOCKED"
    assert not reopened.get("active_policy") and not reopened.get("canary_ratio")
    assert result["scopes"][0]["reason"] == "policy_release_authorization_unavailable"

    from types import SimpleNamespace

    from app.application.agent_orchestrator.run_repository import InMemoryAgentRunRepository
    from app.application.agent_orchestrator.task_dispatcher import AgentTaskDispatcher
    from app.application.agent_orchestrator.task_execution_repository import (
        InMemoryTaskExecutionRepository,
    )

    monkeypatch.setattr(
        "app.application.neuro_learning.maybe_trigger_online_learner",
        lambda: result,
    )
    for callback in (
        "app.application.local_file_access.indexer.schedule_local_file_observations",
        "app.application.dataset_rag.auto_sync_scheduler.ensure_source_observer",
    ):
        monkeypatch.setattr(callback, lambda: {"status": "ok"})
    monkeypatch.setattr(
        "app.neuro_bus.bus.get_neuro_bus", lambda: SimpleNamespace(is_running=False)
    )
    dispatcher = AgentTaskDispatcher(
        run_repository=InMemoryAgentRunRepository(),
        execution_repository=InMemoryTaskExecutionRepository(),
    )
    dispatcher._recover_feedback()
    health = dispatcher.snapshot()["feedback"]["learning"]
    assert health["scope_issues"] == ["policy_release_authorization_unavailable"]
    assert "scopes" not in health and scope not in json.dumps(health)
    assert storage.LearningStore(store._factory).state(scope) == reopened


def test_training_exception_keeps_previously_acknowledged_window(ledger, monkeypatch):
    store, _ = ledger
    scope = seed_attested(store)

    def crash(*args, **kwargs):
        raise OSError("candidate artifact write failed")

    monkeypatch.setattr(consumer.OnlineLearner, "update_policy", crash)
    result = consumer.consume_learning_feedback(window_size=200, update_threshold=3)
    state = store.state(scope)
    assert result["scopes"][0]["reason"] == "consumer_error"
    assert len(state["window"]) > 3
    assert state["offset"] > 0 and state["lease_until"] == 0
    assert not state.get("active_policy")


def test_no_routing_attribution_does_not_invent_a_label(ledger, monkeypatch):
    _, factory = ledger
    run = verified_run(monkeypatch)
    save_run(factory, run)
    result = service.record_verified_run_feedback(run_id=run.run_id, user_id=run.user_id)
    sample = rows(factory)[0]
    assert result["eligible"] is False
    assert sample["action"] == "" and sample["extra"]["policy_version"] == ""
    assert sample["extra"]["routing_attribution"] == "missing_routing_decision"
    assert sample["success"] is True  # Business fact remains available independently.


def test_failed_action_without_behavior_support_never_proves_improvement():
    row = observation()
    row["success"] = False
    assert consumer._supported_propensities(row) is None
    row["extra"]["behavior_probabilities"] = [0, 0, 1]
    assert consumer._supported_propensities(row) is None
    assert not consumer._improved({"count": 1000, "candidate": 1.0, "baseline": 0.0})


def test_scope_discovery_does_not_starve_tenants_after_first_page(ledger):
    store, _ = ledger
    all_scopes = set()
    for i in range(103):
        with store.transaction() as db:
            all_scopes.add(
                store.append(observation(i, tenant_id=str(i + 1)), session=db, attested=True)[
                    "scope"
                ]
            )
    first = store.scopes(limit=100)
    assert len(first) == 100
    for scope in first:
        token, state = store.claim(scope)
        state.update(offset=store.samples(scope, 0)[-1]["sequence"], last_observed=100.0)
        store.checkpoint(scope, token, state, release=True)
    assert set(store.scopes(limit=3)) == all_scopes - set(first)


def test_scope_discovery_revisits_idle_scope_during_continuous_backlog(ledger):
    store, factory = ledger
    def append_verified(index, tenant):
        with store.transaction() as db:
            sample = store.append(observation(index, tenant_id=tenant), session=db, attested=True)
            assert sample["eligible"]
            return sample["scope"]

    scopes = {str(i + 1): append_verified(i, str(i + 1)) for i in range(6)}
    idle = scopes["1"]

    def acknowledge(scope, observed):
        claim = store.claim(scope)
        assert claim is not None
        token, state = claim
        samples = store.samples(scope, int(state.get("offset") or 0))
        state.update(
            offset=samples[-1]["sequence"] if samples else state.get("offset", 0),
            last_observed=observed,
        )
        store.checkpoint(scope, token, state, release=True)

    for tenant, scope in scopes.items():
        acknowledge(scope, 1.0 if tenant == "1" else 2.0)

    visits = []
    for round_index in range(8):
        for i in range(2, 7):
            append_verified(100 + round_index * 6 + i, str(i))
        # Reopen from the same durable database, not in-memory scheduler state.
        store = storage.LearningStore(factory)
        selected = store.scopes(limit=5)
        assert len(selected) == 5
        if idle in selected:
            visits.append(round_index)
        for scope in selected:
            acknowledge(scope, 3.0 + round_index)
    assert visits and visits[0] == 0
    assert all(b - a <= 2 for a, b in zip(visits, visits[1:]))
    assert 7 - visits[-1] <= 1


def test_parallel_legacy_importers_never_regress_checkpoint(ledger, tmp_path):
    _, factory = ledger
    path = tmp_path / "parallel.jsonl"
    path.write_text("\n".join(storage.canonical(observation(i)) for i in range(8)) + "\n")
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: service.migrate_legacy_feedback(path, limit=1), range(8)))
    assert sum(row["imported"] for row in results) == 8
    assert len(rows(factory)) == 8
    assert service.migrate_legacy_feedback(path)["offset"] == path.stat().st_size


def test_torch_candidate_never_mutates_live_weights(ledger):
    torch = pytest.importorskip("torch")
    # Service suites may install a torch import stub without a real NN backend.
    pytest.importorskip("torch.nn", reason="Real PyTorch NN backend is required")
    from app.neuro_bus.routing.online_learner import OnlineLearner
    from app.neuro_bus.routing.policy_nn import RoutingMLP

    baseline = RoutingMLP()
    baseline.policy_identity = {"policy_version": "fixture-v1", "weights_sha256": "a" * 64}
    before = {key: tensor.clone() for key, tensor in baseline.state_dict().items()}
    learner = OnlineLearner(update_threshold=1)
    learner.record_decision([0.1] * 16, 2, reward=1.0, success=True, propensity=1.0)
    assert learner.update_policy(scope="a" * 64, base_policy=baseline)
    assert all(torch.equal(before[key], tensor) for key, tensor in baseline.state_dict().items())
    assert learner.last_candidate["stage"] == "shadow"


def _policy_state(scope, version="v1", *, previous=None, shadow=None):
    active = {"scope": scope, "version": version, "stage": "full", "baseline_success_rate": 1.0}
    return {
        "active_policy": active,
        "previous_policy": previous,
        "candidate": shadow or copy.deepcopy(active),
        "mode": "full",
        "canary_ratio": 1.0,
        "offset": 0,
        "evaluation_offset": 0,
        "release_epoch": "epoch-current",
        "monitor_after_sequence": 0,
        "window": [],
        "holdout": [],
    }


def _failures(scope, version="v1", epoch="epoch-current", *, start=0):
    result = []
    for i in range(start, start + 20):
        row = dict(
            observation(i, policy_version=version, release_epoch=epoch), success=False, reward=0.0
        )
        row.update(event_id=storage.digest(row), scope=scope, eligible=True, sequence=i + 1)
        result.append(row)
    return result


def test_crash_after_ingestion_replays_evaluation_before_rollback(ledger, monkeypatch):
    store, factory = ledger
    scope = storage.scope_for(observation()["extra"])
    monkeypatch.setattr(consumer, "reviewed_release", lambda scope, policy, stage: True)
    for row in _failures(scope):
        with store.transaction() as db:
            store.append(row, session=db, attested=True)
    token, _ = store.claim(scope)
    store.checkpoint(scope, token, _policy_state(scope), release=True)
    real_checkpoint = storage.LearningStore.checkpoint

    def crash_after_commit(self, scope, token, state, *, release=False):
        real_checkpoint(self, scope, token, state, release=release)
        if not release:
            raise SystemExit("worker killed after durable ingestion")

    monkeypatch.setattr(storage.LearningStore, "checkpoint", crash_after_commit)
    with pytest.raises(SystemExit):
        consumer.consume_learning_feedback(update_threshold=100)
    persisted = storage.LearningStore(factory).state(scope)
    assert persisted["offset"] == 20 and persisted["evaluation_offset"] == 0
    now = storage.time.time()
    monkeypatch.setattr(storage.time, "time", lambda: now + 400)
    monkeypatch.setattr(storage.LearningStore, "checkpoint", real_checkpoint)
    consumer.consume_learning_feedback(update_threshold=100)
    recovered = storage.LearningStore(factory).state(scope)
    assert recovered["evaluation_offset"] == 20
    assert recovered["active_policy"] is None
    assert recovered["last_rollback"]["version"] == "v1"


@pytest.mark.parametrize("separate_page", [False, True])
def test_late_unknown_outcome_removes_original_label_from_monitor(
    ledger, monkeypatch, separate_page
):
    store, _ = ledger
    scope = storage.scope_for(observation()["extra"])
    monkeypatch.setattr(consumer, "reviewed_release", lambda scope, policy, stage: True)
    failures = _failures(scope)
    token, _ = store.claim(scope)
    store.checkpoint(scope, token, _policy_state(scope), release=True)

    # Nineteen failures alone cannot trigger a rollback. The twentieth is
    # superseded by an unknown outcome on the same task root.
    def append_failure(row):
        with store.transaction() as db:
            store.append(row, session=db, attested=True)

    for row in failures[:19]:
        append_failure(row)
    if separate_page:
        consumer.consume_learning_feedback(update_threshold=100)
        assert len(store.state(scope)["monitor_window"]) == 19

    append_failure(failures[19])
    replacement = dict(failures[0], trace_id="later-unknown", success=None, reward=None)
    with store.transaction() as db:
        store.append(replacement, session=db, attested=False)
    consumer.consume_learning_feedback(update_threshold=100)
    state = store.state(scope)
    assert state["active_policy"]["version"] == "v1"
    assert len(state["monitor_window"]) == 19
    assert {consumer._task_identity(row) for row in state["monitor_window"]} == {
        consumer._task_identity(row) for row in failures[1:]
    }


def test_evaluation_replay_does_not_restore_a_label_already_superseded_at_ingestion():
    scope = storage.scope_for(observation()["extra"])
    old = _failures(scope)[0]
    newer = dict(old, sequence=501, success=None, reward=None, eligible=False)
    state = {"outcome_window": [newer], "shadow_window": [old], "monitor_window": [old]}
    assert consumer._latest_evaluation_feedback(
        state, [old], source_current=lambda row: True
    ) == []
    assert state["shadow_window"] == state["monitor_window"] == []


def test_failed_evaluation_does_not_commit_partial_policy_state(ledger, monkeypatch):
    store, _ = ledger
    scope = seed_attested(store, 5)
    token, _ = store.claim(scope)
    store.checkpoint(scope, token, _policy_state(scope), release=True)

    def fail_after_partial_change(scope, state, rows):
        state["active_policy"] = None
        raise OSError("evaluation interrupted")

    monkeypatch.setattr(consumer, "_advance_candidate", fail_after_partial_change)
    consumer.consume_learning_feedback(update_threshold=100)
    state = store.state(scope)
    assert state["active_policy"]["version"] == "v1"
    assert state["evaluation_offset"] == 0 and state["offset"] == 5


def test_new_shadow_keeps_active_monitor_and_previous_rollback_is_not_self_referential(monkeypatch):
    monkeypatch.setattr(consumer, "reviewed_release", lambda scope, policy, stage: True)
    monkeypatch.setattr(consumer, "load_learned_policy", lambda scope, policy: object())
    scope = storage.scope_for(observation()["extra"])
    shadow = {
        "version": "v2",
        "stage": "shadow",
        "training_task_ids": [],
        "holdout": {"task_ids": []},
        "created_sequence": 0,
    }
    state = _policy_state(scope, shadow=shadow)
    consumer._advance_candidate(scope, state, _failures(scope))
    assert state["active_policy"] is None
    assert state["candidate"]["stage"] == "rejected"
    v1 = {"version": "v1", "stage": "full", "baseline_success_rate": 1.0}
    state = _policy_state(scope, "v2", previous=v1)
    consumer._advance_candidate(scope, state, _failures(scope, "v2"))
    assert state["active_policy"]["version"] == "v1" and state["previous_policy"] is None
    consumer._advance_candidate(
        scope, state, _failures(scope, "v1", state["release_epoch"], start=100)
    )
    assert state["active_policy"] is None and state["canary_ratio"] == 0


def test_late_previous_release_outcomes_do_not_advance_current_canary(monkeypatch):
    monkeypatch.setattr(consumer, "reviewed_release", lambda scope, policy, stage: True)
    scope = storage.scope_for(observation()["extra"])
    state = _policy_state(scope)
    state["active_policy"]["stage"] = "canary"
    state.update(mode="canary", canary_ratio=0.1)
    old = _failures(scope, epoch="previous-epoch")
    consumer._advance_active_policy(scope, state, old)
    assert state["monitor_window"] == [] and state["canary_ratio"] == 0.1


def test_stale_workers_cannot_replace_other_candidate_bytes(ledger, monkeypatch, tmp_path):
    from app.neuro_bus.routing import online_learner

    monkeypatch.setattr(
        online_learner, "save_policy_state_dict", lambda path, model: path.write_bytes(model)
    )
    with ThreadPoolExecutor(max_workers=4) as pool:
        digests = list(
            pool.map(
                lambda value: online_learner._save_candidate(value, "a" * 64),
                [b"old-worker", b"new-worker", b"old-worker", b"new-worker"],
            )
        )
    assert digests[0] == digests[2] != digests[1] == digests[3]
    directory = tmp_path / "policies" / "learned" / ("a" * 64)
    assert (directory / f"{digests[0]}.pt").read_bytes() == b"old-worker"
    assert (directory / f"{digests[1]}.pt").read_bytes() == b"new-worker"
    assert not list(directory.glob("*.pending"))


def test_bad_original_receipt_is_deferred_without_starving_good_source(ledger, monkeypatch):
    store, factory = ledger
    good = verified_run(monkeypatch)
    bind_decision(store, good)
    save_run(factory, good)
    bad = copy.deepcopy(good)
    bad.run_id = "a-malformed-source"
    save_run(factory, bad)
    with factory.begin() as db:
        record = db.get(AgentRunRecord, bad.run_id)
        payload = json.loads(record.payload_json)
        payload["final_output"]["non_finite"] = float("nan")
        record.payload_json = json.dumps(payload)
    result = service.reconcile_verified_run_feedback()
    assert result["source_errors"] == 1 and result["eligible"] == 1
    assert service.reconcile_verified_run_feedback()["observed"] == 0
    assert storage.LearningStore(factory).statistics()["blocked_source_errors"] == 1
    with factory() as db:
        assert (
            db.get(TaskLifecycleIdempotency, (storage.SOURCE_MODULE, bad.user_id, bad.run_id))
            is None
        )


def test_legacy_nonfinite_or_bad_metadata_is_quarantined_and_does_not_stop_sql(ledger, tmp_path):
    store, factory = ledger
    scope = seed_attested(store, 5)
    path = tmp_path / "malformed.jsonl"
    path.write_text('{"reward":NaN}\n{"extra":7}\n' + storage.canonical(observation(99)) + "\n")
    result = service.run_learning_tick(log_path=path, update_threshold=100)
    assert result["legacy_import"]["imported"] == 3
    assert store.state(scope)["offset"] > 0
    quarantined = [row for row in rows(factory) if row.get("outcome") == "legacy.invalid"]
    assert len(quarantined) == 2 and all(not row["eligible"] for row in quarantined)
    path.write_bytes(b"x" * (1024 * 1024 + 1))
    result = service.run_learning_tick(log_path=path, update_threshold=100)
    assert result["legacy_import"]["status"] == "blocked"
    assert result["scopes"] and result["status"] == "degraded"


@pytest.mark.parametrize("failure", ["deep", "decode", "encode"])
def test_legacy_recursive_row_is_quarantined_and_sql_continues(
    ledger, tmp_path, monkeypatch, failure
):
    store, factory = ledger
    scope = seed_attested(store, 5)
    path = tmp_path / "recursive.jsonl"
    before = (storage.canonical(observation(98)) + "\n").encode()
    after = (storage.canonical(observation(99)) + "\n").encode()
    bad = b'{"extra":{},"outcome":"recursive"}\n'
    if failure == "deep":
        bad = b'{"extra":{},"payload":' + b"[" * 20000 + b"0" + b"]" * 20000 + b"}\n"
    elif failure == "decode":
        original_loads = service.json.loads

        def recursive_loads(value, *args, **kwargs):
            if value == bad:
                raise RecursionError("legacy decoder depth")
            return original_loads(value, *args, **kwargs)

        monkeypatch.setattr(service.json, "loads", recursive_loads)
    else:
        original_canonical = service.canonical

        def recursive_canonical(value):
            if value.get("outcome") == "recursive":
                raise RecursionError("legacy encoder depth")
            return original_canonical(value)

        monkeypatch.setattr(service, "canonical", recursive_canonical)

    raw = before + bad + after
    path.write_bytes(raw)
    result = service.run_learning_tick(log_path=path, update_threshold=100)
    assert result["legacy_import"]["imported"] == 3
    assert result["legacy_import"]["offset"] == len(raw)
    assert not result["legacy_import"]["pending"]
    assert "replanning_optimization" in result
    assert storage.LearningStore(factory).state(scope)["offset"] > 0
    imported = [
        row
        for row in rows(factory)
        if row.get("trace_id") in {"trace-98", "trace-99", hashlib.sha256(bad).hexdigest()}
    ]
    assert [row["trace_id"] for row in imported] == [
        "trace-98",
        hashlib.sha256(bad).hexdigest(),
        "trace-99",
    ]
    assert imported[1]["outcome"] == "legacy.invalid"
    assert imported[1]["extra"]["parse_error"] is True
    assert all(not row["eligible"] for row in imported)
    count = len(rows(factory))
    assert service.migrate_legacy_feedback(path)["imported"] == 0
    assert len(rows(factory)) == count
    assert path.read_bytes() == raw


@pytest.mark.parametrize("canary", [False, True])
def test_real_router_freezes_exact_scope_decision_and_original_features(
    ledger, monkeypatch, canary
):
    from app.application.agent_orchestrator.task_models import mod_id_of_run
    from app.neuro_bus.routing import policy_router

    store, factory = ledger
    run = verified_run(monkeypatch)
    run.status = "running"
    save_run(factory, run)
    identity = {
        "run_id": run.run_id,
        "user_id": run.user_id,
        "tenant_id": "7",
        "mod_id": mod_id_of_run(run),
        "intent_confidence": 0.71,
    }
    scope = storage.scope_for(identity)
    token, state = store.claim(scope)
    cohort = (
        int(storage.digest([scope, run.metadata["task_context"]["root_run_id"]])[:13], 16) / 16**13
    )
    ratio = (1 + cohort) / 2 if canary else 1.0
    state.update(
        mode="canary" if canary else "full", canary_ratio=ratio, release_epoch="fixture-epoch"
    )
    store.checkpoint(scope, token, state, release=True)
    model = {"policy_version": "fixture-version", "weights_sha256": "a" * 64}
    monkeypatch.setattr(
        policy_router, "get_policy", lambda **_: SimpleNamespace(policy_identity=model)
    )
    monkeypatch.setattr(
        policy_router,
        "predict_with_receipt",
        lambda features, **kw: (
            2,
            0.9,
            {
                "policy_version": "fixture-version",
                "weights_sha256": "a" * 64,
                "behavior_probabilities": [0.0, 0.0, 1.0],
            },
        ),
    )
    decision = policy_router.decide_processor_with_policy(run.message, extra=identity)
    assert decision.metadata["event_id"]
    run.metadata["routing_decision"] = decision.metadata
    run.status = "completed"
    save_run(factory, run)
    assert service.record_verified_run_feedback(run_id=run.run_id, user_id=run.user_id)["eligible"]
    sample = rows(factory)[-1]
    assert sample["features"][6] == 0.71
    assert sample["extra"]["policy_version"] == "fixture-version"
    assert sample["extra"]["release_epoch"] == "fixture-epoch"
    if canary:
        assert sample["extra"]["behavior_probabilities"] is None
        assert sample["extra"]["assignment_probability"] == ratio
        assert consumer._eligible_sample(sample, monitoring=True)
        assert not consumer._eligible_sample(sample)


def test_router_uses_one_release_snapshot_for_ratio_and_model(ledger, monkeypatch):
    from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run
    from app.neuro_bus.routing import policy_router

    _, factory = ledger
    run = verified_run(monkeypatch)
    run.status = "running"
    save_run(factory, run)
    identity = {
        "run_id": run.run_id,
        "user_id": run.user_id,
        "tenant_id": tenant_id_of_run(run),
        "mod_id": mod_id_of_run(run),
    }
    calls = []
    release = {"mode": "full", "canary_ratio": 1.0, "active_policy": {"version": "old"}}
    model = {"policy_version": "old", "weights_sha256": "a" * 64}

    def state(scope):
        calls.append(scope)
        assert len(calls) == 1
        return release

    def predict(features, *, scope, release, policy_version):
        assert release["active_policy"]["version"] == policy_version == "old"
        return 2, 0.8, {**model, "behavior_probabilities": [0.0, 0.0, 1.0]}

    monkeypatch.setattr(storage.LearningStore, "state", lambda self, scope: state(scope))
    monkeypatch.setattr(
        policy_router, "get_policy", lambda **_: SimpleNamespace(policy_identity=model)
    )
    monkeypatch.setattr(policy_router, "predict_with_receipt", predict)
    assert policy_router.decide_processor_with_policy(run.message, extra=identity) is not None
    assert len(calls) == 1


def test_completed_task_cannot_backfill_original_routing_decision(ledger, monkeypatch):
    _, factory = ledger
    run = verified_run(monkeypatch)
    save_run(factory, run)
    assert (
        service.record_routing_decision_for_run(
            identity={"run_id": run.run_id, "user_id": run.user_id, "tenant_id": "7", "mod_id": ""},
            text=run.message,
            processor="conscious",
            features=[0.1] * 16,
            policy={"policy_version": "forged-after-outcome"},
        )
        is None
    )


def test_reviewed_routing_release_uses_exact_evidence_and_separate_rollout_grants(
    ledger, monkeypatch
):
    torch = pytest.importorskip("torch")
    pytest.importorskip("torch.nn", reason="Real PyTorch NN backend is required")
    from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run
    from app.neuro_bus.routing import online_learner, policy_nn, policy_release
    from app.neuro_bus.routing.policy_paths import writable_policies_dir

    store, _ = ledger
    original = verified_run(monkeypatch)
    owner = {
        "user_id": original.user_id,
        "tenant_id": tenant_id_of_run(original),
        "mod_id": mod_id_of_run(original),
    }
    scope = storage.scope_for(owner)

    def record_sample(db, i, *, action, success, **feedback):
        run = copy.deepcopy(original)
        run.run_id = f"review-test-{i}"
        run.status = "completed" if success else "failed"
        run.metadata["task_context"].update(task_id=f"task-{i}", root_run_id=f"root-{i}")
        payload = run.to_dict()
        db.add(
            AgentRunRecord(
                run_id=run.run_id,
                user_id=run.user_id,
                status=run.status,
                message=run.message,
                payload_json=storage.canonical(payload),
                created_at=run.created_at,
                updated_at=run.updated_at,
            )
        )
        row = observation(
            i,
            **owner,
            run_id=run.run_id,
            source="agent_run_sql_readback",
            source_payload_sha256=storage.digest(payload),
            **feedback,
        )
        row.update(action=action, success=success, reward=float(success))
        store.append(row, session=db, attested=True)

    spec = policy_nn.policy_model_spec()
    # Two real weight files make deterministic, different routing decisions.
    artifacts = []
    for chosen in (0, 2):
        model = policy_nn.RoutingMLP()
        with torch.no_grad():
            for parameter in model.parameters():
                parameter.zero_()
            model.net[-1].bias[chosen] = 1.0
        artifacts.append(
            {
                "version": storage.digest(["test", chosen]),
                "purpose": "routing",
                "model_spec": spec,
                "scope": scope,
                "sha256": online_learner._save_candidate(model, scope),
            }
        )
    baseline, candidate = artifacts
    policy_dir = writable_policies_dir()
    entry = {**baseline, "acceptance": "PASS", "path": f"learned/{scope}/{baseline['sha256']}.pt"}
    (policy_dir / "manifest.json").write_text(
        json.dumps({"active_version": baseline["version"], "policies": [entry]})
    )
    baseline_identity = policy_nn.get_policy(scope=scope).policy_identity

    with store.transaction() as db:
        for i in range(241):
            choice = i % 3
            record_sample(
                db,
                i,
                action=storage.ROUTING_ACTIONS[choice],
                success=choice == 2,
                behavior_probabilities=[1 / 3] * 3,
            )
    samples = store.samples(scope, 0, limit=500)
    training, heldout, shadow = samples[:1], samples[1:121], samples[121:]
    candidate.update(
        stage="shadow",
        status="candidate",
        lineage_status="VALID",
        experiment={"baseline_artifact": baseline, "baseline_policy": baseline_identity},
        training_sample_ids=[training[0]["event_id"]],
        training_task_ids=[consumer._task_identity(training[0])],
        source_manifest=consumer._source_manifest(training),
        evaluation_source_manifest=consumer._source_manifest(heldout),
        created_sequence=heldout[-1]["sequence"],
        baseline_success_rate=1 / 3,
    )
    candidate["holdout"] = consumer._evaluate(scope, candidate, heldout)
    assert consumer._improved(candidate["holdout"])
    state = {"candidate": candidate, "offset": shadow[-1]["sequence"]}
    consumer._advance_candidate(scope, state, shadow)
    assert consumer._improved(candidate["shadow"]) and not state.get("active_policy")
    request = candidate["release_request_sha256"]
    assert isinstance(request, str) and len(request) == 64
    monkeypatch.setattr(policy_release, "REVIEWED_RELEASE_SHA256", frozenset({request}))
    consumer._advance_candidate(scope, state, [])
    assert state["mode"] == "canary" and state["canary_ratio"] == 0.05
    token, _ = store.claim(scope)
    store.checkpoint(scope, token, state, release=True)
    assert policy_nn.predict_with_receipt([0.1] * 16, scope=scope)[0] == 2
    frozen = copy.deepcopy(state)
    modified = copy.deepcopy(state)
    modified["active_policy"]["holdout"]["count"] += 1
    assert policy_nn.get_policy(scope=scope, release=modified) is None
    assert policy_nn.get_policy(scope=scope, release={**state, "canary_ratio": 1.0}) is None
    assert policy_nn.get_policy(scope="a" * 64, release=state) is None
    with store.transaction() as db:
        for i in range(300, 320):
            record_sample(
                db,
                i,
                action="conscious",
                success=True,
                policy_version=candidate["version"],
                release_epoch=state["release_epoch"],
            )
    monitoring = store.samples(scope, state["offset"])
    state["offset"] = monitoring[-1]["sequence"]
    consumer._advance_candidate(scope, state, monitoring)
    full_request = state["active_policy"]["release_request_sha256"]
    assert full_request != request and state["mode"] == "canary"
    monkeypatch.setattr(
        policy_release, "REVIEWED_RELEASE_SHA256", frozenset({request, full_request})
    )
    consumer._advance_candidate(scope, state, [])
    assert state["mode"] == "full" and state["canary_ratio"] == 1.0
    token, _ = store.claim(scope)
    store.checkpoint(scope, token, state, release=True)
    assert (
        policy_nn.get_policy(scope=scope).policy_identity["weights_sha256"] == candidate["sha256"]
    )
    previous = copy.deepcopy(state["active_policy"])
    rollback = _policy_state(scope, version="withdrawn", previous=previous)
    consumer._advance_candidate(scope, rollback, [])
    assert rollback["active_policy"] == previous and rollback["mode"] == "full"
    weights = policy_dir / "learned" / scope / f"{previous['sha256']}.pt"
    weights.write_bytes(b"damaged artifact")
    rollback = _policy_state(scope, version="withdrawn", previous=previous)
    consumer._advance_candidate(scope, rollback, [])
    assert rollback["active_policy"] is None and rollback["mode"] == "shadow"
    monkeypatch.setattr(policy_release, "REVIEWED_RELEASE_SHA256", frozenset())
    assert policy_nn.get_policy(scope=scope, release=frozen) is None
    consumer._advance_candidate(scope, state, [])
    assert state["mode"] == "shadow" and state["active_policy"] is None
    assert state["last_rollback"]["reason"] == "policy_release_authorization_withdrawn"


def test_revocation_cannot_restore_an_unreviewed_legacy_previous_policy():
    scope = storage.scope_for(observation()["extra"])
    previous = {"version": "legacy", "stage": "full", "baseline_success_rate": 1.0}
    state = _policy_state(scope, version="current", previous=previous)
    consumer._rollback(scope, state, state["active_policy"], "policy_release_authorization_withdrawn")
    assert state["active_policy"] is None
    assert state["mode"] == "shadow" and state["canary_ratio"] == 0


@pytest.mark.parametrize("failure", [None, FileNotFoundError, ValueError])
def test_rollback_never_persists_an_unloadable_previous_policy(ledger, monkeypatch, failure):
    store, factory = ledger
    scope = storage.scope_for(observation()["extra"])
    previous = {"version": "previous", "stage": "full"}
    state = _policy_state(scope, version="withdrawn", previous=previous)
    monkeypatch.setattr(
        consumer, "reviewed_release", lambda scope, policy, stage: policy["version"] == "previous"
    )

    def load_previous(requested_scope, policy):
        assert requested_scope == scope and policy == previous
        if failure is not None:
            raise failure("unavailable previous artifact")
        return None

    monkeypatch.setattr(consumer, "load_learned_policy", load_previous)
    token, _ = store.claim(scope)
    consumer._advance_candidate(scope, state, [])
    store.checkpoint(scope, token, state, release=True)
    recovered = storage.LearningStore(factory).state(scope)
    assert recovered["mode"] == "shadow" and recovered["canary_ratio"] == 0
    assert recovered["active_policy"] is None and recovered["previous_policy"] is None
    assert recovered["last_rollback"]["reason"] == "policy_release_authorization_withdrawn"


def test_damaged_source_error_recovery(admission_sessions, monkeypatch):
    factory = admission_sessions
    for model in (AgentRunRecord, NeuroEventLog, TaskLifecycleIdempotency, TaskLifecycleRecord):
        model.__table__.create(factory.kw["bind"])
    monkeypatch.setattr(service, "get_learning_store", lambda: storage.LearningStore(factory))
    good = verified_run(monkeypatch)
    bind_decision(storage.LearningStore(factory), good)
    save_run(factory, good)
    module = "neuro.learning.source-error.v1"
    version = "2020-01-01T00:00:00+00:00"
    valid = {"source_version": version, "attempts": 1, "retry_after": 0, "error": "ValueError"}
    damaged = ["{", "[]", "null", '{"attempts":1,' + json.dumps(valid)[1:]]
    damaged.extend(
        json.dumps({**valid, key: value})
        for key, value in (
            ("attempts", "bad"),
            ("attempts", True),
            ("attempts", 0),
            ("attempts", 1.2),
            ("attempts", 2**63),
            ("retry_after", float("nan")),
            ("retry_after", float("inf")),
            ("retry_after", "0"),
            ("retry_after", False),
            ("source_version", []),
            ("source_version", " "),
            ("source_version", "2021-34-21T00:00:00Z"),
        )
    )
    # More than one page must not consume the single healthy slot.
    damaged += ["{"] * 65
    later = json.dumps({**valid, "retry_after": 4_000_000_000})
    with factory.begin() as db:
        for i, body in enumerate([*damaged, later]):
            key = f"bad-{i:03}"
            db.add(
                AgentRunRecord(
                    run_id=key,
                    user_id="other",
                    status="completed",
                    message="",
                    payload_json="{",
                    created_at=version,
                    updated_at=version,
                )
            )
            db.add(
                TaskLifecycleRecord(module=module, tenant_id="other", task_id=key, body_json=body)
            )
    for attempt in range(3):
        factory.kw["bind"].dispose()
        recovery = service.reconcile_verified_run_feedback(limit=1)
        assert recovery["acknowledged"] == recovery["eligible"] == int(attempt == 0)
        assert recovery["invalid_source_errors"] == len(damaged)
        with factory() as db:
            ack = service._feedback_ack_module(db)
            assert db.get(TaskLifecycleIdempotency, (ack, good.user_id, good.run_id))
            assert not db.scalar(
                select(TaskLifecycleIdempotency).where(
                    TaskLifecycleIdempotency.module == ack,
                    TaskLifecycleIdempotency.tenant_id == "other",
                )
            )
            assert list(
                db.scalars(
                    select(TaskLifecycleRecord.body_json)
                    .where(TaskLifecycleRecord.module == module)
                    .order_by(TaskLifecycleRecord.task_id)
                )
            ) == [*damaged, later]
        samples = [row for row in rows(factory) if row["eligible"]]
        assert len(samples) == 1 and samples[0]["success"] is True
    with factory.begin() as db:
        db.get(TaskLifecycleRecord, (module, "other", "bad-000")).body_json = json.dumps(valid)
    assert service.reconcile_verified_run_feedback(limit=1)["source_errors"] == 1
    with factory() as db:
        retried = json.loads(db.get(TaskLifecycleRecord, (module, "other", "bad-000")).body_json)
        assert retried["attempts"] == 2 and retried["retry_after"] > service.time.time()


def test_valid_source_waits_for_repair_then_bypasses_previous_version_delay(ledger, monkeypatch):
    store, factory = ledger
    run = verified_run(monkeypatch)
    bind_decision(store, run)
    save_run(factory, run)
    key = ("neuro.learning.source-error.v1", run.user_id, run.run_id)
    with factory.begin() as db:
        db.add(
            TaskLifecycleRecord(module=key[0], tenant_id=key[1], task_id=key[2], body_json="null")
        )
    result = service.reconcile_verified_run_feedback()
    assert result["invalid_source_errors"] == 1 and result["observed"] == 0
    with factory.begin() as db:
        failure = db.get(TaskLifecycleRecord, key)
        assert failure.body_json == "null"
        assert (
            db.get(TaskLifecycleIdempotency, (service._feedback_ack_module(db), *key[1:])) is None
        )
        failure.body_json = json.dumps(
            {
                "source_version": "2020-01-01T00:00:00Z",
                "attempts": 1,
                "retry_after": 4_000_000_000,
            }
        )
    result = service.reconcile_verified_run_feedback()
    assert result["eligible"] == result["acknowledged"] == 1
    with factory() as db:
        assert db.get(TaskLifecycleRecord, key) is None
    assert service.reconcile_verified_run_feedback()["observed"] == 0


def test_source_recovery_does_not_quarantine_database_failure(ledger, monkeypatch):
    from sqlalchemy.exc import OperationalError

    store, factory = ledger
    run = verified_run(monkeypatch)
    bind_decision(store, run)
    save_run(factory, run)

    def unavailable(*_args):
        raise OperationalError("read", {}, OSError("offline"))

    with monkeypatch.context() as patch:
        patch.setattr(service, "_record_committed_run", unavailable)
        with pytest.raises(OperationalError):
            service.reconcile_verified_run_feedback()
    assert store.statistics()["blocked_source_errors"] == 0
    assert service.reconcile_verified_run_feedback()["eligible"] == 1


def test_source_error_tick_preserves_recovery_and_withdrawal(
    admission_sessions, monkeypatch, tmp_path
):
    factory = admission_sessions
    for model in (AgentRunRecord, NeuroEventLog, TaskLifecycleIdempotency, TaskLifecycleRecord):
        model.__table__.create(factory.kw["bind"])
    for module in (storage, service, consumer):
        monkeypatch.setattr(module, "get_learning_store", lambda: storage.LearningStore(factory))
    monkeypatch.setenv("XCAGI_ROUTING_POLICIES_DIR", str(tmp_path / "policies"))
    store = storage.LearningStore(factory)
    good = verified_run(monkeypatch)
    bind_decision(store, good)
    save_run(factory, good)
    version = "2020-01-01T00:00:00+00:00"
    maximum = 2**63 - 1
    module = "neuro.learning.source-error.v1"
    with factory.begin() as db:
        for key, body in [
            ("broken", "{"),
            (
                "saturated",
                json.dumps({"source_version": version, "attempts": maximum, "retry_after": 0}),
            ),
        ]:
            db.add(
                AgentRunRecord(
                    run_id=key,
                    user_id="other",
                    status="completed",
                    message="",
                    payload_json="{",
                    created_at=version,
                    updated_at=version,
                )
            )
            db.add(
                TaskLifecycleRecord(module=module, tenant_id="other", task_id=key, body_json=body)
            )

    path = tmp_path / "empty.jsonl"
    result = service.run_learning_tick(log_path=path, update_threshold=100)
    assert result["status"] == "degraded"
    assert result["source_recovery"]["acknowledged"] == 1
    assert result["source_recovery"]["invalid_source_errors"] == 1
    assert result["source_recovery"]["source_errors"] == 1
    (sample,) = [row for row in rows(factory) if row["eligible"]]
    assert store.state(sample["scope"])["outcome_counts"]["verified_success"] == 1
    assert service.revoke_learning_evidence(
        identity=sample["extra"],
        event_id=sample["event_id"],
        reason="withdraw prior task experience",
    )["ok"]
    factory.kw["bind"].dispose()
    resumed = service.run_learning_tick(log_path=path, update_threshold=100)
    assert not store.state(sample["scope"])["window"]
    assert store.state(sample["scope"])["outcome_counts"]["withdrawn_evidence"] == 1
    assert resumed["source_recovery"]["observed"] == 0
    assert resumed["source_recovery"]["invalid_source_errors"] == 1
    with factory() as db:
        assert db.get(TaskLifecycleRecord, (module, "other", "broken")).body_json == "{"
        saturated = json.loads(
            db.get(TaskLifecycleRecord, (module, "other", "saturated")).body_json
        )
        assert saturated["attempts"] == maximum and saturated["retry_after"] > 0
        for key in ("broken", "saturated"):
            assert not db.get(
                TaskLifecycleIdempotency, (service._feedback_ack_module(db), "other", key)
            )
