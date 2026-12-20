"""Persisted learning events must isolate input recursion failures."""

import json

import pytest
from sqlalchemy import select

from app.application import neuro_learning as service
from app.db.models.agent import AgentRunRecord
from app.db.models.neuro_event_log import NeuroEventLog
from app.db.models.task_lifecycle import TaskLifecycleIdempotency, TaskLifecycleRecord
from app.infrastructure import neuro_learning as storage
from app.neuro_bus.routing import learning_consumer as consumer
from tests.fixtures.task_admission import admission_sessions as admission_sessions
from tests.test_application.test_verified_result_feedback import verified_run
from tests.test_neuro_bus.test_learning_sql_recovery import bind_decision, observation, save_run


@pytest.fixture
def persisted_ledger(admission_sessions, monkeypatch, tmp_path):
    factory = admission_sessions
    for model in (AgentRunRecord, NeuroEventLog, TaskLifecycleIdempotency, TaskLifecycleRecord):
        model.__table__.create(factory.kw["bind"])
    for module in (storage, service, consumer):
        monkeypatch.setattr(module, "get_learning_store", lambda: storage.LearningStore(factory))
    monkeypatch.setenv("XCAGI_ROUTING_POLICIES_DIR", str(tmp_path / "policies"))
    return storage.LearningStore(factory), factory


@pytest.mark.parametrize("failure", ["decode", "digest"])
def test_persisted_event_recursion_does_not_starve_other_observations(
    persisted_ledger, monkeypatch, failure
):
    store, factory = persisted_ledger
    with store.transaction() as db:
        before = store.append(observation(1), session=db, attested=True)
        bad = store.append(observation(2), session=db, attested=True)
        after = store.append(observation(3), session=db, attested=True)
        other = store.append(observation(4, mod_id="b"), session=db, attested=True)
    with factory.begin() as db:
        record = db.scalar(
            select(NeuroEventLog).where(NeuroEventLog.correlation_id == bad["event_id"])
        )
        if failure == "decode":
            record.payload = '{"extra":{},"payload":' + "[" * 20000 + "0" + "]" * 20000 + "}"
        raw = record.payload
    if failure == "digest":
        original_digest = storage.digest

        def recursive_digest(value):
            if isinstance(value, dict) and value.get("trace_id") == "trace-2":
                raise RecursionError("persisted observation digest depth")
            return original_digest(value)

        monkeypatch.setattr(storage, "digest", recursive_digest)
    reopened = storage.LearningStore(factory)
    samples = reopened.samples(before["scope"], 0)
    assert [row["event_id"] for row in samples] == [
        before["event_id"],
        bad["event_id"],
        after["event_id"],
    ]
    assert samples[0]["eligible"] and samples[2]["eligible"]
    assert not samples[1]["eligible"]
    assert samples[1]["source_validation"] == {"status": "INVALID", "reason": "invalid_observation"}
    assert reopened.refresh_samples(before["scope"], samples) == samples
    assert reopened.samples(other["scope"], 0)[0]["eligible"]
    with factory() as db:
        assert (
            db.scalar(
                select(NeuroEventLog.payload).where(NeuroEventLog.correlation_id == bad["event_id"])
            )
            == raw
        )


def test_persisted_original_run_depth_invalidates_only_bound_sample(persisted_ledger, monkeypatch):
    store, factory = persisted_ledger
    run = verified_run(monkeypatch)
    bind_decision(store, run)
    save_run(factory, run)
    bound = service.record_verified_run_feedback(run_id=run.run_id, user_id=run.user_id)
    assert bound["eligible"]
    raw = '{"metadata":{},"payload":' + "[" * 20000 + "0" + "]" * 20000 + "}"
    with factory.begin() as db:
        db.get(AgentRunRecord, run.run_id).payload_json = raw
    with store.transaction() as db:
        healthy = store.append(observation(99, mod_id="b"), session=db, attested=True)
    reopened = storage.LearningStore(factory)
    sample = next(
        row for row in reopened.samples(bound["scope"], 0) if row["event_id"] == bound["event_id"]
    )
    assert not sample["eligible"]
    assert sample["source_validation"] == {
        "status": "INVALID",
        "reason": "source_changed_or_missing",
    }
    assert reopened.samples(healthy["scope"], 0)[0]["eligible"]
    with factory() as db:
        assert db.get(AgentRunRecord, run.run_id).payload_json == raw


@pytest.mark.parametrize(
    "failure",
    [
        "malformed",
        "event_decode",
        "row_digest",
        "projection_digest",
        "source_decode",
        "source_digest",
        "oversized_int",
        "invalid_kind",
    ],
)
def test_decomposition_recall_isolates_persisted_depth(persisted_ledger, monkeypatch, failure):
    store, factory = persisted_ledger
    intent, rules = "a" * 64, "b" * 64
    observed_at = "2026-01-01T00:00:00Z"

    def append_pattern(db, tag, mod_id):
        source_payload = {"metadata": {}, "probe": tag}
        db.add(
            AgentRunRecord(
                run_id=tag,
                user_id="owner",
                status="completed",
                message="fixture",
                payload_json=storage.canonical(source_payload),
                created_at=observed_at,
                updated_at=observed_at,
            )
        )
        projection = {
            "kind": "success_pattern",
            "status": "completed",
            "plan_sha256": storage.digest(tag),
            "observed_at": observed_at,
            "rule_set_sha256": rules,
            "intent_sha256": intent,
            "nodes": [{"tool_id": "fixture-tool", "action": "read"}],
            "observed_actions": [],
        }
        projection["projection_sha256"] = storage.digest(projection)
        row = observation(
            tag,
            mod_id=mod_id,
            run_id=tag,
            source="agent_run_sql_readback",
            source_payload_sha256=storage.digest(source_payload),
            decomposition_experience=projection,
        )
        return store.append(row, session=db, decomposition_attested=True)

    with store.transaction() as db:
        healthy = append_pattern(db, "healthy", "a")
        bad = append_pattern(db, "bad", "a")
        other = append_pattern(db, "other", "b")
    deep = '{"metadata":{},"payload":' + "[" * 20000 + "0" + "]" * 20000 + "}"
    with factory.begin() as db:
        record = db.scalar(
            select(NeuroEventLog).where(NeuroEventLog.correlation_id == bad["event_id"])
        )
        source = db.get(AgentRunRecord, "bad")
        if failure == "malformed":
            record.payload = "{"
        elif failure == "event_decode":
            record.payload = deep
        elif failure == "source_decode":
            source.payload_json = deep
        elif failure == "oversized_int":
            record.payload = '{"extra":{},"payload":' + "1" * 5000 + "}"
        elif failure == "invalid_kind":
            damaged = json.loads(record.payload)
            damaged["extra"]["decomposition_experience"]["kind"] = []
            record.payload = storage.canonical(damaged)
        raw_event, raw_source = record.payload, source.payload_json

    original_digest = storage.digest
    bad_plan = original_digest("bad")

    def recursive_digest(value):
        if isinstance(value, dict) and (
            (failure == "row_digest" and value.get("trace_id") == "trace-bad")
            or (failure == "projection_digest" and value.get("plan_sha256") == bad_plan)
            or (failure == "source_digest" and value.get("probe") == "bad")
        ):
            raise RecursionError("persisted decomposition digest depth")
        return original_digest(value)

    monkeypatch.setattr(storage, "digest", recursive_digest)
    reopened = storage.LearningStore(factory)
    options = {
        "intent_sha256": intent,
        "available_actions": {("fixture-tool", "read")},
        "rule_set_sha256": rules,
        "verify_source": lambda source, projection: (
            original_digest(source.run_id) == projection["plan_sha256"]
        ),
    }
    for _ in range(3):
        patterns = reopened.decomposition_experiences(healthy["scope"], **options)
        assert [row["source_event_id"] for row in patterns] == [healthy["event_id"]]
        assert patterns[0]["permission_granted"] is False
        assert [
            row["source_event_id"]
            for row in reopened.decomposition_experiences(other["scope"], **options)
        ] == [other["event_id"]]

    # Actual verification errors are not persisted-input errors and must propagate.
    def broken_verifier(source, projection):
        raise RecursionError("verifier failure")

    with pytest.raises(RecursionError, match="verifier failure"):
        reopened.decomposition_experiences(
            healthy["scope"], **{**options, "verify_source": broken_verifier}
        )
    assert reopened.revoke(healthy["scope"], healthy["event_id"], reason="test revocation")
    assert reopened.decomposition_experiences(healthy["scope"], **options) == []
    with factory() as db:
        assert db.scalar(
            select(NeuroEventLog.payload).where(NeuroEventLog.correlation_id == bad["event_id"])
        ) == raw_event
        assert db.get(AgentRunRecord, "bad").payload_json == raw_source
