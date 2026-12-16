"""Persisted learning events must isolate input recursion failures."""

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
