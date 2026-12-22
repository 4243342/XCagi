"""A damaged historical row must neither run nor prevent a fresh chat from running."""

from __future__ import annotations

import json

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.application.agent_orchestrator.run_models import AgentRun, utc_now_iso
from app.application.agent_orchestrator.subtask_contract_migration import defer_queue_candidate
from app.application.agent_orchestrator.task_execution_models import _deadline
from app.application.agent_orchestrator.task_execution_sql_repository import (
    SQLAlchemyTaskExecutionRepository,
)
from app.db.models.agent import AgentRunRecord, AgentTaskExecutionRecord
from app.db.models.task_lifecycle import TaskLifecycleRecord
from tests.fixtures.task_admission import admission_sessions as admission_sessions


def _storage(sessions):
    AgentRunRecord.__table__.create(sessions.kw["bind"])
    return SQLAlchemyTaskExecutionRepository(session_factory=sessions), sessions


@pytest.fixture
def storage():
    engine = create_engine("sqlite://")
    try:
        yield _storage(sessionmaker(bind=engine))
    finally:
        engine.dispose()


def _admit(queue, sessions, message, *, priority=100):
    run = AgentRun("owner", message, status="queued")
    payload = json.dumps({"run_id": run.run_id, "user_id": run.user_id, "status": run.status})
    with sessions.begin() as db:
        db.add(
            AgentRunRecord(
                run_id=run.run_id,
                user_id=run.user_id,
                status=run.status,
                message=message,
                payload_json=payload,
                created_at=run.created_at,
                updated_at=run.updated_at,
            )
        )
    return queue.enqueue(run, priority=priority)


def _leased_pair(queue, sessions, message="write"):
    old = _admit(queue, sessions, message, priority=0)
    claim = queue.claim("original", lease_seconds=10)
    assert claim.run_id == old.run_id
    return old, claim, _admit(queue, sessions, "你好")


def _claim_once(queue, expected, owner="next", *, now=None):
    claimed = queue.claim(owner, lease_seconds=60, now=now)
    assert claimed and claimed.run_id == expected.run_id and claimed.execution_count == 1
    return claimed


def _receipt(db, row):
    return db.get(TaskLifecycleRecord, ("agent", row.tenant_id, row.run_id))


def _assert_pending_write(queue, sessions, old):
    saved = queue.get(old.run_id)
    assert saved.state == "unknown" and saved.last_error_code == "needs_verification"
    assert saved.execution_count == 1 and saved.recovery_count == 0
    with sessions() as db:
        body = json.loads(_receipt(db, old).body_json)
        assert body["effects"] == ["pending-write"]
        return body


@pytest.mark.parametrize(
    "fault",
    [
        "string",
        "array",
        "empty_array",
        "history",
        "json",
        "effects",
        "duplicate",
        "surrogate",
        "overflow",
    ],
)
def test_damaged_queue_window_does_not_starve_chat(storage, fault):
    queue, sessions = storage
    previous = [_admit(queue, sessions, str(i), priority=0) for i in range(8)]
    good = _admit(queue, sessions, "只回复两个字：正常")
    evidence = {}
    with sessions.begin() as db:
        for row in previous:
            run = db.get(AgentRunRecord, row.run_id)
            receipt = _receipt(db, row)
            if fault == "history":
                receipt.body_json = '{"history":{},"effects":["old-write"]}'
            elif fault == "effects":
                receipt.body_json = '{"history":[],"effects":1}'
            elif fault == "duplicate":
                receipt.body_json = '{"history":[],"effects":["open-write"],"effects":[]}'
            elif fault == "surrogate":
                receipt.body_json = '{"history":[{"code":"\\ud800"}],"effects":[]}'
            elif fault == "overflow":
                receipt.body_json = '{"history":[{"at":1e309}],"effects":[]}'
            elif fault == "json":
                receipt.body_json = '{"history":['
            else:
                payload = json.loads(run.payload_json)
                bad_context = {"string": "invalid", "array": [1], "empty_array": []}[fault]
                payload["metadata"] = {"runtime_context": bad_context}
                run.payload_json = json.dumps(payload)
            evidence[row.run_id] = run.payload_json, receipt.body_json

    now = utc_now_iso()
    assert queue.claim("first", lease_seconds=60, now=now) is None
    _claim_once(queue, good, now=now)
    with sessions() as db:
        for row in previous:
            saved = queue.get(row.run_id)
            assert saved.state == "queued" and not saved.lease_owner
            assert saved.execution_count == saved.recovery_count == 0
            assert saved.available_at > now
            run = db.get(AgentRunRecord, row.run_id)
            receipt = _receipt(db, row)
            assert (run.payload_json, receipt.body_json) == evidence[row.run_id]


def test_expired_damaged_receipt_never_replays_or_blocks_a_chat(storage):
    queue, sessions = storage
    old, claim, good = _leased_pair(queue, sessions)
    payload = '{"history":null,"effects":["open-write"]}'
    with sessions.begin() as db:
        _receipt(db, old).body_json = payload
    current = claim.lease_expires_at
    _claim_once(queue, good, "replacement", now=current)
    after = queue.get(old.run_id)
    assert after.execution_count == 1 and after.recovery_count == 0
    assert after.state == "running" and after.lease_owner == claim.lease_owner
    assert after.lease_expires_at == current and after.available_at > current
    with sessions() as db:
        assert _receipt(db, old).body_json == payload


def test_old_receipt_read_cannot_defer_a_renewed_claim(storage):
    queue, sessions = storage
    old = _admit(queue, sessions, "write")
    claim = queue.claim("original", lease_seconds=10)
    renewed = _deadline(claim.lease_expires_at, 30)
    with sessions.begin() as db:
        stale = db.get(AgentTaskExecutionRecord, old.run_id)
        db.query(AgentTaskExecutionRecord).filter_by(run_id=old.run_id).update(
            {"lease_expires_at": renewed}, synchronize_session=False
        )
        assert stale.lease_expires_at == claim.lease_expires_at
        defer_queue_candidate(db, stale, current=claim.lease_expires_at, reason="invalid_receipt")
    actual = queue.get(old.run_id)
    assert actual.lease_expires_at == renewed
    assert actual.available_at == old.available_at
    assert actual.updated_at == claim.updated_at


def test_repaired_record_becomes_eligible_without_a_replacement_run(storage):
    queue, sessions = storage
    old = _admit(queue, sessions, "read", priority=0)
    good = _admit(queue, sessions, "你好")
    with sessions.begin() as db:
        record = db.get(AgentRunRecord, old.run_id)
        original = record.payload_json
        damaged = json.loads(original)
        damaged["metadata"] = {"runtime_context": [1]}
        record.payload_json = json.dumps(damaged)
    now = utc_now_iso()
    _claim_once(queue, good, "first", now=now)
    deferred = queue.get(old.run_id)
    with sessions.begin() as db:
        db.get(AgentRunRecord, old.run_id).payload_json = original
    assert queue.claim("early", lease_seconds=60, now=now) is None
    claimed = _claim_once(queue, old, now=deferred.available_at)
    assert claimed.recovery_count == 0


@pytest.mark.parametrize(
    "fault", ["truncated", "nested", "wrong_id", "string", "empty_array", "pairs"]
)
def test_unreadable_run_cannot_be_admitted_as_a_normal_root(storage, fault):
    queue, sessions = storage
    old = _admit(queue, sessions, "original", priority=0)
    good = _admit(queue, sessions, "你好")
    with sessions.begin() as db:
        row = db.get(AgentRunRecord, old.run_id)
        data = json.loads(row.payload_json)
        if fault == "truncated":
            raw = '{"run_id":'
        elif fault == "nested":
            raw = "[" * 3000 + "0" + "]" * 3000
        elif fault == "wrong_id":
            raw = json.dumps({**data, "run_id": "other"})
        else:
            metadata = {"string": "bad", "empty_array": [], "pairs": [["key", "value"]]}[fault]
            raw = json.dumps({**data, "metadata": metadata})
        row.payload_json = raw

    now = utc_now_iso()
    _claim_once(queue, good, "first", now=now)
    saved = queue.get(old.run_id)
    assert saved.available_at > now and not saved.lease_owner
    assert saved.execution_count == saved.recovery_count == 0
    with sessions() as db:
        assert db.get(AgentRunRecord, old.run_id).payload_json == raw


@pytest.mark.parametrize("receipt", [None, "{}", '{"effects":[]}', '{"history":[]}'])
def test_legacy_omitted_history_and_context_remain_claimable(storage, receipt):
    queue, sessions = storage
    old = _admit(queue, sessions, "legacy")
    with sessions.begin() as db:
        body = _receipt(db, old)
        if receipt is None:
            db.delete(body)
        else:
            body.body_json = receipt
    _claim_once(queue, old, "worker")
    assert queue.lifecycle(old.run_id)["history"][-1]["code"] == "worker_claimed"


@pytest.mark.parametrize("legacy", ["null_metadata", "absent_run"])
def test_legacy_null_metadata_and_standalone_queue_remain_claimable(storage, legacy):
    queue, sessions = storage
    old = _admit(queue, sessions, "legacy")
    with sessions.begin() as db:
        row = db.get(AgentRunRecord, old.run_id)
        if legacy == "absent_run":
            db.delete(row)
        else:
            row.payload_json = json.dumps({**json.loads(row.payload_json), "metadata": None})
    _claim_once(queue, old, "worker")


@pytest.mark.parametrize("expired", [False, True], ids=["queued", "expired"])
def test_malformed_effect_entries_do_not_block_chat(admission_sessions, expired):
    queue, sessions = _storage(admission_sessions)
    previous = []
    for index in range(8):
        row = _admit(queue, sessions, f"old-{index}", priority=0)
        if expired:
            row = queue.claim("original", run_id=row.run_id, lease_seconds=10)
        previous.append(row)
    good = _admit(queue, sessions, "你好")
    now = previous[-1].lease_expires_at if expired else utc_now_iso()
    invalid = [{}, ["write"], None, 1, False, "", "  ", {"step_id": "write"}]
    originals = {}
    with sessions.begin() as db:
        for row, entry in zip(previous, invalid, strict=True):
            payload = json.dumps({"history": [], "effects": ["pending-write", entry]})
            before = db.get(AgentTaskExecutionRecord, row.run_id)
            originals[row.run_id] = (
                payload,
                before.lease_owner,
                before.lease_expires_at,
                before.heartbeat_at,
            )
            _receipt(db, row).body_json = payload

    assert queue.claim("poll", now=now, lease_seconds=60) is None
    _claim_once(queue, good, now=now)
    with sessions() as db:
        for row in previous:
            saved = db.get(AgentTaskExecutionRecord, row.run_id)
            assert saved.available_at > now
            assert saved.state == row.state
            assert saved.execution_count == row.execution_count
            assert saved.recovery_count == row.recovery_count
            evidence = _receipt(db, row)
            assert (
                evidence.body_json,
                saved.lease_owner,
                saved.lease_expires_at,
                saved.heartbeat_at,
            ) == originals[row.run_id]


def test_valid_unresolved_effect_still_requires_verification(admission_sessions):
    queue, sessions = _storage(admission_sessions)
    old, claim, good = _leased_pair(queue, sessions)
    with sessions.begin() as db:
        _receipt(db, old).body_json = '{"history":[],"effects":["pending-write"]}'
    _claim_once(queue, good, now=claim.lease_expires_at)
    _assert_pending_write(queue, sessions, old)


@pytest.mark.parametrize(
    "metadata",
    [
        {"runtime_type": "xiaox", "xiaox_runtime": {"calls": {"first": 7}}},
        {"runtime_type": "xiaox", "xiaox_runtime": {"calls": [{"child_run_id": "entry"}]}},
        {"runtime_type": "xiaox", "xiaox_runtime": {"calls": {"first": {"child_run_id": ["x"]}}}},
        {"execution": {"active_time": {"segments": [{"lease_owner": "original"}]}}},
    ],
)
def test_expired_unreadable_time_record_does_not_block_chat(admission_sessions, metadata):
    queue, sessions = _storage(admission_sessions)
    old, claim, good = _leased_pair(queue, sessions)
    with sessions.begin() as db:
        run = db.get(AgentRunRecord, old.run_id)
        damaged = json.dumps({**json.loads(run.payload_json), "metadata": metadata})
        run.payload_json = damaged
        original = _receipt(db, old).body_json
    _claim_once(queue, good, now=claim.lease_expires_at)
    saved = queue.get(old.run_id)
    assert saved.execution_count == 1 and saved.recovery_count == 0
    assert saved.lease_owner == "original" and saved.available_at > claim.lease_expires_at
    with sessions() as db:
        assert db.get(AgentRunRecord, old.run_id).payload_json == damaged
        assert _receipt(db, old).body_json == original


def test_unreadable_later_child_rolls_back_earlier_timing_write(admission_sessions, monkeypatch):
    from app.application.agent_runtime import verification_budget
    from app.domain.task_lifecycle.queue_time_records import InvalidQueueTimeRecord

    queue, sessions = _storage(admission_sessions)
    old, claim, good = _leased_pair(queue, sessions, "original")

    def interrupted(db, execution, *, now):
        assert execution.run_id == old.run_id
        db.get(AgentRunRecord, old.run_id).message = "partial timing update"
        db.flush()
        raise InvalidQueueTimeRecord("invalid later segment")

    monkeypatch.setattr(verification_budget, "observe_queue_time", interrupted)
    _claim_once(queue, good, now=claim.lease_expires_at)
    with sessions() as db:
        assert db.get(AgentRunRecord, old.run_id).message == "original"
        assert db.get(AgentTaskExecutionRecord, old.run_id).available_at > claim.lease_expires_at
        assert db.get(AgentTaskExecutionRecord, good.run_id).execution_count == 1


def test_expired_duplicate_effects_after_restart_never_replays_write(admission_sessions):
    queue, sessions = _storage(admission_sessions)
    old, claim, good = _leased_pair(queue, sessions)
    damaged = '{"history":[],"effects":["pending-write"],"effects":[]}'
    with sessions.begin() as db:
        _receipt(db, old).body_json = damaged

    restored = SQLAlchemyTaskExecutionRepository(session_factory=sessions)
    _claim_once(restored, good, now=claim.lease_expires_at)
    saved = restored.get(old.run_id)
    assert saved.state == "running" and saved.lease_owner == "original"
    assert saved.execution_count == 1 and saved.recovery_count == 0
    assert saved.available_at > claim.lease_expires_at
    with sessions.begin() as db:
        receipt = _receipt(db, old)
        assert receipt.body_json == damaged
        # Simulate restoration from an authoritative copy, not an automatic repair.
        receipt.body_json = json.dumps(
            {"history": [{"note": "核对 📋"}], "effects": ["pending-write"]}
        )

    reopened = SQLAlchemyTaskExecutionRepository(session_factory=sessions)
    assert reopened.claim("later", now=saved.available_at, lease_seconds=60) is None
    body = _assert_pending_write(reopened, sessions, old)
    assert body["history"][0]["note"] == "核对 📋"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("execution_count", -1),
        ("execution_count", 2**31 - 1),
        ("recovery_count", -1),
        ("recovery_count", 2**31 - 1),
        ("finished_at", "2026-01-01T00:00:00Z"),
        ("lease_owner", "unfinished-worker"),
        ("lease_expires_at", "2099-01-01T00:00:00Z"),
        ("heartbeat_at", "2026-01-01T00:00:00Z"),
    ],
)
def test_inconsistent_queue_columns_do_not_consume_claim_window(admission_sessions, field, value):
    queue, sessions = _storage(admission_sessions)
    old = [_admit(queue, sessions, f"old-{i}", priority=0) for i in range(8)]
    good = _admit(queue, sessions, "你好")
    with sessions.begin() as db:
        for row in old:
            setattr(db.get(AgentTaskExecutionRecord, row.run_id), field, value)
    assert queue.claim("targeted", run_id=old[0].run_id, lease_seconds=60) is None
    _claim_once(queue, good, "healthy")
    assert queue.claim("duplicate", lease_seconds=60) is None
    with sessions.begin() as db:
        for row in old:
            stored = db.get(AgentTaskExecutionRecord, row.run_id)
            assert getattr(stored, field) == value
            assert stored.state == "queued" and stored.updated_at == row.updated_at
        setattr(db.get(AgentTaskExecutionRecord, old[0].run_id), field, getattr(old[0], field))
    _claim_once(queue, old[0], "repaired")


@pytest.mark.parametrize("field", ["priority", "execution_count", "recovery_count"])
@pytest.mark.parametrize("value", ["broken", 0.25])
def test_sqlite_non_integer_queue_fields_do_not_block_chat(storage, field, value):
    queue, sessions = storage
    old = _admit(queue, sessions, "old", priority=0)
    good = _admit(queue, sessions, "正常")
    with sessions.begin() as db:
        setattr(db.get(AgentTaskExecutionRecord, old.run_id), field, value)
    assert queue.claim("direct", run_id=old.run_id, lease_seconds=60) is None
    _claim_once(queue, good, "healthy")
    with sessions() as db:
        damaged = db.get(AgentTaskExecutionRecord, old.run_id)
        assert getattr(damaged, field) == value
        assert damaged.state == "queued" and not damaged.lease_owner


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("execution_count", -1),
        ("recovery_count", 2**31 - 1),
        ("finished_at", "2026-01-01T00:00:00Z"),
    ],
)
def test_invalid_expired_lease_is_preserved(admission_sessions, field, value):
    queue, sessions = _storage(admission_sessions)
    old = _admit(queue, sessions, "old", priority=0)
    original = queue.claim("original", run_id=old.run_id, lease_seconds=10)
    good = _admit(queue, sessions, "你好")
    with sessions.begin() as db:
        setattr(db.get(AgentTaskExecutionRecord, old.run_id), field, value)
    _claim_once(queue, good, now=original.lease_expires_at)
    with sessions() as db:
        saved = db.get(AgentTaskExecutionRecord, old.run_id)
        assert getattr(saved, field) == value
        assert saved.state == "running" and saved.lease_owner == "original"
        assert saved.heartbeat_at == original.heartbeat_at
        assert saved.lease_expires_at == original.lease_expires_at
