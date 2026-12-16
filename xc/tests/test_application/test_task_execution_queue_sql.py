"""SQL waiting transitions must settle only the worker's verified original effects."""

from __future__ import annotations

import copy
import json
import sqlite3
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Query, sessionmaker

from app.application.agent_orchestrator.result_verification import verified_effect_receipt
from app.application.agent_orchestrator.run_models import AgentRun, AgentStep
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.task_execution_models import dispatched_run_state
from app.application.agent_orchestrator.task_execution_repository import (
    SQLAlchemyTaskExecutionRepository,
)
from app.db.models.agent import AgentRunRecord, AgentTaskExecutionRecord
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.result_verification import _adapter, _runtime


@pytest.fixture
def waiting_effect(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'queue-receipts.sqlite'}")
    sessions = sessionmaker(bind=engine)
    runs = SQLAlchemyAgentRunRepository(session_factory=sessions)
    queue = SQLAlchemyTaskExecutionRepository(session_factory=sessions)

    def execute(
        *,
        target="waiting_approval",
        verified=True,
        commit=True,
        queue_owner=None,
        queue_tenant=None,
        extra_effect=False,
    ):
        memory, runner, run, step, context, _readback, dispatches, charges = _runtime(
            tmp_path, monkeypatch
        )
        runs.save(run)
        queued_run = copy.deepcopy(run)
        if queue_owner is not None:
            queued_run.user_id = queue_owner
        if queue_tenant is not None:
            queued_run.metadata["runtime_context"]["tenant_id"] = queue_tenant
        queue.enqueue(queued_run)
        claim = queue.claim("original-worker", lease_seconds=600)
        assert claim is not None
        assert queue.mark_open_effect(
            run.run_id,
            step.step_id,
            owner_id=claim.lease_owner,
            execution_count=claim.execution_count,
        )
        if extra_effect:
            assert queue.mark_open_effect(
                run.run_id,
                "unbound-effect",
                owner_id=claim.lease_owner,
                execution_count=claim.execution_count,
            )
        if not verified:
            _adapter(
                monkeypatch,
                lambda **_: {
                    "status": "inconclusive",
                    "code": "source_unavailable",
                    "checks": [],
                },
            )
        runner.repository = memory
        runner.execute_step(run, step, runtime_context=context, node_outputs={})
        assert len(dispatches) == len(charges) == 1
        assert verified_effect_receipt(run, step) is verified
        run.steps.append(
            AgentStep(
                node_id="next",
                tool_id="custom_business" if target == "waiting_approval" else "clarify",
                action="next",
                status="waiting_user",
            )
        )
        run.status = "waiting_user"
        run.final_output = {"execution_state": target}
        assert dispatched_run_state(run)[0] == (target if verified else "unknown")
        if commit:
            runs.save(run)
        return SimpleNamespace(
            run=run,
            step=step,
            queue=queue,
            runs=runs,
            claim=claim,
            business_database=tmp_path / "actual-effect.sqlite3",
        )

    yield execute
    engine.dispose()


def _finish(case, **kwargs):
    return case.queue.finish(
        case.run.run_id,
        kwargs.pop("owner_id", case.claim.lease_owner),
        kwargs.pop("target", "waiting_approval"),
        execution_count=kwargs.pop("execution_count", case.claim.execution_count),
        **kwargs,
    )


def _one_business_write(case):
    with sqlite3.connect(case.business_database) as db:
        assert db.execute("SELECT id,name FROM effects ORDER BY id LIMIT 2").fetchall() == [
            (1, "A")
        ]


def test_sql_queue_priority_receipts_match_storage_and_memory(tmp_path):
    from app.application.agent_orchestrator.task_execution_repository import (
        InMemoryTaskExecutionRepository,
    )

    engine = create_engine(f"sqlite:///{tmp_path / 'priority-receipts.sqlite'}")
    queue = SQLAlchemyTaskExecutionRepository(session_factory=sessionmaker(bind=engine))
    memory = InMemoryTaskExecutionRepository()
    try:
        pairs = [(AgentRun(user_id="owner", message=f"priority {p}"), p) for p in (100, 1, 0)]
        for run, priority in pairs:
            expected = memory.enqueue(run, priority=priority)
            receipt = queue.enqueue(run, priority=priority)
            assert receipt.priority == expected.priority == priority
            assert queue.get(run.run_id).to_dict()["priority"] == priority
            with queue.transaction(read_only=True) as db:
                assert db.get(AgentTaskExecutionRecord, run.run_id).priority == priority
        receipts = queue.list_for_run_ids([run.run_id for run, _ in pairs])
        assert {key: row.priority for key, row in receipts.items()} == {
            run.run_id: priority for run, priority in pairs
        }
        claim = queue.claim("priority-worker", lease_seconds=60)
        expected_claim = memory.claim("priority-worker", lease_seconds=60)
        assert claim is not None and expected_claim is not None
        assert claim.run_id == expected_claim.run_id == pairs[-1][0].run_id
        assert claim.priority == expected_claim.priority == 0
    finally:
        engine.dispose()


def test_expired_effect_without_run_storage_survives_queue_restart(tmp_path):
    url = f"sqlite:///{tmp_path / 'standalone-queue.sqlite'}"
    engine = create_engine(url)
    queue = SQLAlchemyTaskExecutionRepository(session_factory=sessionmaker(bind=engine))
    original = AgentRun(user_id="owner", message="external write")
    queue.enqueue(original, priority=0)
    first = queue.claim("first", lease_seconds=30)
    assert first is not None
    assert queue.mark_open_effect(
        original.run_id, "original-write", owner_id="first", execution_count=first.execution_count
    )
    healthy = AgentRun(user_id="other", message="read inventory")
    queue.enqueue(healthy)
    engine.dispose()

    engine = create_engine(url)
    reopened = SQLAlchemyTaskExecutionRepository(session_factory=sessionmaker(bind=engine))
    try:
        claimed = reopened.claim("replacement", lease_seconds=30, now=first.lease_expires_at)
        assert claimed is not None and claimed.run_id == healthy.run_id
        fenced = reopened.get(original.run_id)
        assert (fenced.state, fenced.last_error_code) == ("unknown", "needs_verification")
        assert fenced.execution_count == first.execution_count and not fenced.lease_owner
        assert reopened.lifecycle(original.run_id)["effects"] == ["original-write"]
        assert reopened.claim("again", lease_seconds=30, run_id=original.run_id) is None
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    "variation",
    [
        "matched",
        "missing",
        "bad-json",
        "malformed-steps",
        "missing-id",
        "array",
        "other-run",
        "other-tenant",
        "other-task",
        "other-user",
        "row-user",
        "row-status",
    ],
)
def test_expired_effect_requires_original_run_receipt(waiting_effect, variation):
    case = waiting_effect()
    original_id = case.run.run_id
    with case.queue.transaction() as db:
        row = db.get(AgentRunRecord, original_id)
        payload = json.loads(row.payload_json)
        if variation == "missing":
            db.delete(row)
        elif variation == "bad-json":
            row.payload_json = "{"
        elif variation == "missing-id":
            del payload["run_id"]
            row.payload_json = json.dumps(payload)
        elif variation == "malformed-steps":
            payload["steps"] = 17
            row.payload_json = json.dumps(payload)
        elif variation == "array":
            row.payload_json = "[]"
        elif variation == "row-user":
            row.user_id = "unrelated-owner"
        elif variation == "row-status":
            row.status = "cancelled"
        elif variation in {"other-run", "other-tenant", "other-task", "other-user"}:
            if variation == "other-run":
                payload["run_id"] = "unrelated-run"
            elif variation == "other-tenant":
                payload["metadata"]["runtime_context"]["tenant_id"] = "unrelated-tenant"
            elif variation == "other-task":
                payload["metadata"]["task_context"] = {"task_id": "unrelated-task"}
            else:
                payload["user_id"] = "unrelated-owner"
            row.payload_json = json.dumps(payload)
        raw = (row.payload_json, row.user_id, row.status)

    if variation in {"missing", "missing-id", "malformed-steps", "bad-json", "array"}:
        assert case.runs.get(original_id) is None
    healthy = AgentRun(user_id="other", message="unrelated queue work")
    case.queue.enqueue(healthy, priority=999)
    claimed = case.queue.claim("replacement", lease_seconds=60, now=case.claim.lease_expires_at)
    assert claimed is not None
    if variation == "matched":
        assert claimed.run_id == original_id
        assert claimed.execution_count == case.claim.execution_count + 1
        assert case.queue.lifecycle(original_id)["effects"] == []
    else:
        assert claimed.run_id == healthy.run_id
        fenced = case.queue.get(original_id)
        assert (fenced.state, fenced.last_error_code) == ("unknown", "needs_verification")
        assert fenced.execution_count == case.claim.execution_count and not fenced.lease_owner
        assert case.queue.lifecycle(original_id)["effects"] == [case.step.step_id]
    with case.queue.transaction(read_only=True) as db:
        saved = db.get(AgentRunRecord, original_id)
        if variation == "missing":
            assert saved is None
        else:
            assert (saved.payload_json, saved.user_id, saved.status) == raw
    _one_business_write(case)


def test_run_mapping_propagates_storage_read_failure():
    from app.application.agent_orchestrator.run_record_mapping import _record_to_run

    class UnreadableRecord:
        @property
        def payload_json(self):
            raise OSError("run storage unavailable")

    with pytest.raises(OSError, match="run storage unavailable"):
        _record_to_run(UnreadableRecord())


@pytest.mark.parametrize("target", ["waiting_approval", "waiting_input", "paused"])
def test_verified_sql_effect_can_yield_to_the_next_original_wait(waiting_effect, target):
    case = waiting_effect(target=target)
    original_call = case.runs.get(case.run.run_id).tool_calls[0].to_dict()
    assert case.queue.lifecycle(case.run.run_id)["effects"] == [case.step.step_id]
    settled = _finish(case, target=target)
    assert settled is not None and settled.state == target
    assert settled.last_error_code != "needs_verification"
    assert case.queue.lifecycle(case.run.run_id)["effects"] == []
    assert case.runs.get(case.run.run_id).tool_calls[0].to_dict() == original_call
    if target == "waiting_approval":
        assert case.queue.resolve_approval(case.run.run_id, "approve", case.run.user_id) is not None
        resumed = case.queue.claim("next-worker", lease_seconds=600)
        assert resumed is not None
        assert resumed.execution_count == case.claim.execution_count + 1
    _one_business_write(case)


@pytest.mark.parametrize(
    "variation",
    ["uncommitted", "wrong-owner", "wrong-tenant", "unverified", "extra-effect"],
)
def test_wait_does_not_settle_unproved_or_cross_scope_effects(waiting_effect, variation):
    case = waiting_effect(
        commit=variation != "uncommitted",
        verified=variation != "unverified",
        queue_owner="different-owner" if variation == "wrong-owner" else None,
        queue_tenant="different-tenant" if variation == "wrong-tenant" else None,
        extra_effect=variation == "extra-effect",
    )
    settled = _finish(case)
    assert settled is not None and settled.state == "unknown"
    assert settled.last_error_code == "needs_verification"
    effects = case.queue.lifecycle(case.run.run_id)["effects"]
    if variation == "extra-effect":
        assert effects == ["unbound-effect"]
    else:
        assert effects == [case.step.step_id]
    _one_business_write(case)


@pytest.mark.parametrize("stale", ["owner", "generation"])
def test_stale_worker_cannot_settle_even_verified_sql_receipts(waiting_effect, stale):
    case = waiting_effect()
    row = case.queue.get(case.run.run_id).to_dict()
    history = case.queue.lifecycle(case.run.run_id)
    assert (
        _finish(
            case,
            owner_id="stale-worker" if stale == "owner" else case.claim.lease_owner,
            execution_count=case.claim.execution_count + (stale == "generation"),
        )
        is None
    )
    assert case.queue.get(case.run.run_id).to_dict() == row
    assert case.queue.lifecycle(case.run.run_id) == history
    _one_business_write(case)


def test_lost_queue_cas_does_not_publish_receipt_settlement(waiting_effect, monkeypatch):
    case = waiting_effect()
    before = case.queue.lifecycle(case.run.run_id)
    row = case.queue.get(case.run.run_id).to_dict()
    update = Query.update

    def lose_transition(query, *args, **kwargs):
        if any(
            entry.get("entity") is AgentTaskExecutionRecord for entry in query.column_descriptions
        ):
            return 0
        return update(query, *args, **kwargs)

    monkeypatch.setattr(Query, "update", lose_transition)
    assert _finish(case) is None
    assert case.queue.get(case.run.run_id).to_dict() == row
    assert case.queue.lifecycle(case.run.run_id) == before
    _one_business_write(case)


@pytest.fixture
def timed_child_ownership_drift(trusted_actor, monkeypatch, tmp_path):
    from app.application.agent_orchestrator.business_write_guard import worker_claim_scope
    from app.application.agent_orchestrator.run_models import utc_now_iso
    from app.application.agent_orchestrator.tool_executor import AgentToolExecutor
    from app.application.agent_runtime.verification_budget import (
        finish_child_time,
        start_child_time,
        time_budget_write,
    )
    from app.db.models.agent import AgentRunRecord
    from tests.fixtures.dispatcher_scenarios import _admit_deferred_timed_child
    from tests.test_application.test_task_dispatcher import _queued_run
    from tests.test_application.test_xiaox_plan_revisions import (
        _controlled_runtime_clock,
        _time_budget_bridge,
    )

    def prepare(*, interval="open", effect=True):
        clock = _controlled_runtime_clock(monkeypatch)
        setup = _time_budget_bridge(trusted_actor, monkeypatch, tmp_path)
        repository = setup.store.repository
        child = _admit_deferred_timed_child(setup, monkeypatch)
        parent = repository.get(setup.run.run_id)
        queue = SQLAlchemyTaskExecutionRepository(session_factory=setup.actor.factory)
        queue.enqueue(parent, requested_by=parent.user_id, priority=0)
        claim = queue.claim("original-parent-worker", lease_seconds=6, run_id=parent.run_id)
        assert claim is not None
        previous = copy.deepcopy(child)
        child.status = "running"
        child.metadata.setdefault("execution", {}).update(state="active", started_at=utc_now_iso())
        with worker_claim_scope(repository, claim, claim.lease_owner):
            with time_budget_write(child.run_id):
                assert start_child_time(repository, child) == clock[0] + 30.0
                assert repository.save_if_unchanged(child, previous)
            if interval == "closed":
                clock[0] += 1.0
                child = repository.get(child.run_id)
                with time_budget_write(child.run_id):
                    finish_child_time(child)
                    repository.save(child)
        if effect:
            assert queue.mark_open_effect(
                parent.run_id,
                f"child:{child.run_id}:{child.steps[0].step_id}",
                owner_id=claim.lease_owner,
                execution_count=claim.execution_count,
            )
        unrelated = _queued_run(setup.actor, "unrelated-after-ownership-drift")
        repository.save(unrelated)
        queue.enqueue(unrelated, priority=10)
        child = repository.get(child.run_id)
        child.metadata["runtime_context"]["parent_run_id"] = "damaged-parent-identity"
        if interval == "other_lease":
            child.metadata["execution"]["active_time"]["segments"][0]["lease_owner"] = (
                "another-lease-owner"
            )
        # Only the persisted corruption is injected. The original admission,
        # worker lease and activity segment above use their real SQL APIs.
        with setup.actor.factory.begin() as db:
            db.get(AgentRunRecord, child.run_id).payload_json = json.dumps(child.to_dict())

        def read_raw_child():
            with setup.actor.factory() as db:
                return db.get(AgentRunRecord, child.run_id).payload_json

        def forbid_replay(*_args, **_kwargs):
            pytest.fail("queue observation must not replay the original child")

        monkeypatch.setattr(AgentToolExecutor, "execute", forbid_replay)
        monkeypatch.setattr(setup.bridge.orchestrator, "execute_dispatched_run", forbid_replay)
        return SimpleNamespace(
            queue=queue,
            repository=repository,
            parent_id=parent.run_id,
            child_id=child.run_id,
            unrelated_id=unrelated.run_id,
            claim=claim,
            clock=clock,
            parent_before=repository.get(parent.run_id).to_dict(),
            child_before=repository.get(child.run_id).to_dict(),
            raw_child_before=read_raw_child(),
            read_raw_child=read_raw_child,
            lifecycle_before=copy.deepcopy(queue.lifecycle(parent.run_id)),
            queue_before=queue.get(parent.run_id).to_dict(),
        )

    return prepare


@pytest.mark.parametrize("effect", [False, True])
def test_expired_child_time_ownership_drift_does_not_starve_unrelated_queue(
    timed_child_ownership_drift, effect
):
    case = timed_child_ownership_drift(effect=effect)
    case.clock[0] += 10.0
    claimed = case.queue.claim("unrelated-worker", lease_seconds=60)
    assert claimed is not None and claimed.run_id == case.unrelated_id
    original = case.queue.get(case.parent_id)
    assert original.state == "unknown" and original.last_error_code == "needs_verification"
    assert original.lease_owner == original.lease_expires_at == ""
    assert original.execution_count == case.claim.execution_count
    assert case.queue.lifecycle(case.parent_id)["effects"] == case.lifecycle_before["effects"]
    assert case.repository.get(case.child_id).to_dict() == case.child_before
    assert case.read_raw_child() == case.raw_child_before
    assert case.repository.get(case.parent_id).to_dict() == case.parent_before
    assert case.queue.claim("must-not-replay", lease_seconds=60, run_id=case.parent_id) is None


@pytest.mark.parametrize("interval", ["closed", "other_lease"])
def test_queue_time_ignores_closed_or_other_lease_child_ownership_drift(
    timed_child_ownership_drift, interval
):
    case = timed_child_ownership_drift(interval=interval, effect=False)
    case.clock[0] += 10.0
    claimed = case.queue.claim("recovery-worker", lease_seconds=60, run_id=case.parent_id)
    assert claimed is not None and claimed.run_id == case.parent_id
    assert claimed.state == "running"
    assert claimed.last_error_code != "needs_verification"
    assert claimed.execution_count == case.claim.execution_count + 1
    assert case.queue.lifecycle(case.parent_id)["effects"] == []
    assert case.repository.get(case.child_id).to_dict() == case.child_before
    assert case.read_raw_child() == case.raw_child_before
    assert case.repository.get(case.parent_id).to_dict() == case.parent_before


def test_live_finish_rolls_back_on_open_child_time_ownership_drift(
    timed_child_ownership_drift,
):
    case = timed_child_ownership_drift()
    case.clock[0] += 1.0
    with pytest.raises(ValueError, match="queue activity child ownership changed"):
        case.queue.finish(
            case.parent_id,
            case.claim.lease_owner,
            "succeeded",
            execution_count=case.claim.execution_count,
        )
    assert case.queue.get(case.parent_id).to_dict() == case.queue_before
    assert case.queue.lifecycle(case.parent_id) == case.lifecycle_before
    assert case.repository.get(case.child_id).to_dict() == case.child_before
    assert case.read_raw_child() == case.raw_child_before
    assert case.repository.get(case.parent_id).to_dict() == case.parent_before


@pytest.mark.parametrize("target", ["succeeded", "waiting_approval"])
def test_same_claim_heartbeat_cannot_strand_settlement(waiting_effect, monkeypatch, tmp_path, target):
    """Renew on an independent SQLite connection between reading and settling the claim."""
    from sqlalchemy.exc import OperationalError

    from app.utils.operational_errors import is_database_lock_error

    case = waiting_effect()
    run_id = case.run.run_id
    engine = create_engine(
        f"sqlite:///{tmp_path / 'queue-receipts.sqlite'}", connect_args={"timeout": 0}
    )
    other = SQLAlchemyTaskExecutionRepository(
        session_factory=sessionmaker(bind=engine), auto_create=False
    )
    before = case.queue.lifecycle(run_id)["history"]
    update = Query.update
    attempted = []

    def renew():
        return other.heartbeat(
            run_id,
            case.claim.lease_owner,
            execution_count=case.claim.execution_count,
            lease_seconds=600,
        )

    def racing_update(query, values, *args, **kwargs):
        if AgentTaskExecutionRecord.state in values and not attempted:
            attempted.append(True)
            try:
                assert renew()
            except OperationalError as exc:
                # No sleep: a busy writer completes first, then the late heartbeat loses.
                assert is_database_lock_error(exc)
        return update(query, values, *args, **kwargs)

    try:
        monkeypatch.setattr(Query, "update", racing_update)
        settled = _finish(case, target=target)
        assert attempted == [True]
        assert settled is not None and settled.state == target
        assert not renew()
        persisted = other.get(run_id)
        assert persisted.state == target
        assert persisted.execution_count == case.claim.execution_count
        assert not persisted.lease_owner
        history = other.lifecycle(run_id)["history"]
        assert history[:-1] == before and history[-1]["to"] == target
        _one_business_write(case)
    finally:
        engine.dispose()


def test_claim_expiring_while_waiting_for_writer_cannot_finish(waiting_effect, monkeypatch):
    from app.application.agent_orchestrator import task_execution_sql_repository as sql_queue

    case = waiting_effect()
    before = case.queue.lifecycle(case.run.run_id)
    row = case.queue.get(case.run.run_id).to_dict()
    begin = sql_queue._begin_queue_write

    def acquire_after_expiry(db):
        begin(db)
        monkeypatch.setattr(sql_queue, "utc_now_iso", lambda: case.claim.lease_expires_at)

    monkeypatch.setattr(sql_queue, "_begin_queue_write", acquire_after_expiry)
    assert _finish(case, target="succeeded") is None
    assert case.queue.get(case.run.run_id).to_dict() == row
    assert case.queue.lifecycle(case.run.run_id) == before
    _one_business_write(case)
