"""A damaged review schedule must not hide an unrelated due checkpoint."""

import json
from contextvars import copy_context
from types import SimpleNamespace

import pytest
from sqlalchemy import event, update
from sqlalchemy.engine import Row

from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_runtime import goal_verification_task as checkpoint
from app.application.agent_runtime import verification_budget as budget
from app.application.agent_runtime.goal_admission import INVENTORY_KEY
from app.application.agent_runtime.verification_budget import JOB_KEY
from app.db.models.agent import AgentRunRecord
from app.infrastructure.xiaox.binding import XiaoxBindingError, XiaoxBindingStore
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.goal_verification_task import _finish, _review
from tests.fixtures.goal_verification_task import review_task as review_task
from tests.fixtures.task_admission import admission_sessions as admission_sessions
from tests.fixtures.xiaox_http_runtime import dynamic_chat_runtime as dynamic_chat_runtime
from tests.fixtures.xiaox_http_runtime import runtime_entry as runtime_entry
from tests.test_application.test_goal_verification_recovery import (
    _forbid_execution,
    _make_due,
)
from tests.test_application.test_goal_verification_recovery import (
    pending_business_review as pending_business_review,
)


def _timeout(state):
    _finish(state, _review(state, status="unavailable", error_code="goal_verification_timeout"))


def _resumable_review(state):
    _timeout(state)
    run = state.repository.get(state.run_id)
    job = run.metadata[JOB_KEY]
    job["next_attempt_at"] = 0
    assert checkpoint.resumable_verification(run, [])
    return run, job


def _assert_single_delivery(state, *, cursor=None):
    scan = {} if cursor is None else {"cursor": cursor, "limit": 2}
    assert checkpoint.enqueue_pending_goal_verifications(repository=state.repository, **scan) == 1
    if cursor is not None:
        assert cursor["run_id"] == state.parent_id
    assert checkpoint.enqueue_pending_goal_verifications(repository=state.repository) == 0
    saved = state.drain(state.parent_id)
    assert saved.final_output["xiaox_result"]["business_completed"] is True
    assert len(state.transports) == len(state.model_requests) == len(state.dispatches) == 1


def _row(key, metadata, *, user="owner", status="queued", include_id=True):
    stamp = "2026-01-01T00:00:00Z"
    payload = {"metadata": metadata}
    if include_id:
        payload.update(user_id=user, run_id=key, status=status)
    return AgentRunRecord(
        run_id=key, user_id=user, message=user, status=status, intent="xiaox.runtime",
        created_at=stamp, updated_at=stamp, payload_json=json.dumps(payload),
    )


@pytest.mark.parametrize("frozen", [True, False])
@pytest.mark.parametrize("field", ["attempts", "next_attempt_at"])
def test_bad_schedule_does_not_consume_scan_window(admission_sessions, frozen, field):
    sessions = admission_sessions
    AgentRunRecord.__table__.create(sessions.kw["bind"])
    repository = SQLAlchemyAgentRunRepository(session_factory=sessions, auto_create=False)
    values = ["invalid", "1e999", {}, [], False, -1, None, 4102444800, 0.5]
    if field == "attempts":
        values = ["1", "invalid", True, 0.5, -1, 0, None, 4, 1]
    with sessions.begin() as db:
        for i, value in enumerate(values):
            job = {"state": "pending", "next_attempt_at": 0, "attempts": 1}
            job[field] = value
            metadata = {JOB_KEY: job}
            if frozen:
                metadata[INVENTORY_KEY] = {"state": "frozen"}
            db.add(_row(f"run-{i}", metadata, user="original", status="blocked", include_id=False))
    cursor = {}
    count = checkpoint.enqueue_pending_goal_verifications(repository=repository, cursor=cursor, limit=1)
    assert count == 0
    assert cursor["run_id"] == "run-8"
    with sessions() as db:
        for i, value in enumerate(values):
            saved = db.get(AgentRunRecord, f"run-{i}")
            assert json.loads(saved.payload_json)["metadata"][JOB_KEY][field] == value


def test_invalid_schedule_never_authorizes_review(review_task):
    run, job = _resumable_review(review_task)
    for field, values in (
        ("attempts", ["bad", True, 0.5, -1, None, [], {}]),
        ("next_attempt_at", ["bad", False, -1, None, [], {}, float("nan"), 10**400]),
    ):
        original = job[field]
        for value in values:
            job[field] = value
            assert not checkpoint.resumable_verification(run, [])
            assert not checkpoint.resumable_verification(run, [], respect_backoff=False)
        job[field] = original
    assert checkpoint.resumable_verification(run, [])


def test_repaired_schedule_recovers_original_review_once(pending_business_review, monkeypatch):
    state = pending_business_review
    _forbid_execution(monkeypatch)
    store = XiaoxBindingStore(state.repository)
    store.update(
        state.parent_id,
        lambda run, _metadata: run.metadata[JOB_KEY].update(next_attempt_at=False),
    )
    assert checkpoint.enqueue_pending_goal_verifications(repository=state.repository) == 0
    assert state.repository.get(state.parent_id).metadata[JOB_KEY]["next_attempt_at"] is False
    assert store.receipt_snapshot(state.parent_id) == state.original_rows
    _make_due(state)
    _assert_single_delivery(state)
    assert store.receipt_snapshot(state.parent_id) == state.original_rows


def _invalid_fields(**groups):
    return [(field, value) for field, values in groups.items() for value in values]


def _damage_review(state, field, value, *, stale=False):
    def block(run, _metadata):
        run.final_output["xiaox_result"] = {"ok": False, "retryable": True}
        run.status = "blocked"
        run.metadata[JOB_KEY]["next_attempt_at"] = 0

    _timeout(state)
    if not stale:
        state.store.update(state.run_id, block)
    state.store.close(state.run_id, "goal_verification_timeout", generation=state.generation)
    with state.actor.factory.begin() as db:
        row = db.get(AgentRunRecord, state.run_id)
        original = row.payload_json
        data = json.loads(original)
        metadata = data["metadata"]
        job, runtime = metadata[JOB_KEY], metadata["xiaox_runtime"]
        if stale:
            data["status"] = row.status = "blocked"
            job["next_attempt_at"] = 0
        if field in ("progress", "batch_checkpoint"):
            runtime["verification_budget"] = {"model_calls": 0, "per_call_cost_units": 1}
            job[field] = value
        elif field == "runtime_goal_verification":
            job["state"] = "needs_work"
            metadata[field] = value
        elif field in ("runtime_requests", "runtime_context", "_xiaox_input_data", "_xiaox_history"):
            metadata[field] = value
        elif field == "xiaox_result":
            data["final_output"][field] = value
        else:
            runtime[field] = value
        row.payload_json = json.dumps(data)
        return original, row.payload_json


@pytest.mark.parametrize(("field", "value"), _invalid_fields(
    runtime_context=[["bad"]], _xiaox_input_data=[["bad"]],
    _xiaox_history=[{"bad": "history"}, [None], [{"role": [], "content": "bad"}]],
    verification_budget=[[]],
    active_budget=[["bad"], {"version": 1}, {
        "version": 1, "initial_seconds": 0, "limit": 60, "verification_seconds": 10,
        "measured": [[0, 10**400]], "unconfirmed": {},
    }],
    runtime_config=[["bad"], {"max_active_seconds": 10**400}],
    runtime_requests=[[], 7], xiaox_result=[["invalid"], {"pending_model_checkpoint": []}],
    calls=[[], *({"old": value} for value in (
        {"child_task_id": "child", "created_at": 42}, {"child_task_id": " "},
        None, {}, {"child_task_id": []},
    ))],
    model_requests=[[], *({"original": value} for value in (
        None, {"state": []}, {"state": "invalid"}, {},
    ))],
))
def test_damaged_review_receipts_are_preserved(review_task, runtime_entry, field, value):
    state = review_task
    original, damaged = _damage_review(state, field, value)
    damaged_run = state.repository.get(state.run_id)
    if field in {
        "model_requests", "calls", "runtime_context", "_xiaox_history",
        "verification_budget", "runtime_config",
    }:
        assert not checkpoint.resumable_verification(damaged_run, [])
    cursor = {}
    enqueue = checkpoint.enqueue_pending_goal_verifications
    assert enqueue(repository=state.repository, cursor=cursor) == 0
    assert cursor["run_id"] == state.run_id
    with state.actor.factory.begin() as db:
        row = db.get(AgentRunRecord, state.run_id)
        assert row.payload_json == damaged
        row.payload_json = original
    assert enqueue(repository=state.repository) == 1
    assert enqueue(repository=state.repository) == 0


_STALE_DAMAGE = {
    "call": ("calls", {"original": None}),
    "progress": ("progress", ["unreadable"]),
    "reports": ("batch_checkpoint", {"reports": 1, "batch_count": 1}),
    "review": ("runtime_goal_verification", ["unreadable"]),
    "context": ("runtime_context", ["bad"]),
    "budget": ("active_budget", {"version": 1, "measured": [[0, 10**400]]}),
    "history": ("_xiaox_history", [{"role": [], "content": "bad"}]),
}


@pytest.mark.parametrize("damage", _STALE_DAMAGE)
def test_bad_call_does_not_block_another_original_review(
    pending_business_review, review_task, monkeypatch, damage
):
    state = pending_business_review
    _, damaged = _damage_review(review_task, *_STALE_DAMAGE[damage], stale=True)
    _make_due(state)
    _forbid_execution(monkeypatch)
    _assert_single_delivery(state, cursor={})
    with state.actor.factory() as db:
        assert db.get(AgentRunRecord, review_task.run_id).payload_json == damaged


@pytest.mark.parametrize(("field", "value"), _invalid_fields(
    progress=[[], None], state=[["pending"]],
    batch_checkpoint=[["invalid"], *({"batch_count": n, "reports": rows}
        for n, rows in [(1, "x"), (1, [None]), (True, []), (1, [{}, {}])])],
))
def test_invalid_review_progress_cannot_admit_a_new_attempt(review_task, field, value):
    run, job = _resumable_review(review_task)
    job[field] = value
    assert not checkpoint.resumable_verification(run, [], respect_backoff=False)


def _watch_sql(bind, *, prefix="", siblings=None):
    statements = []

    @event.listens_for(bind, "before_cursor_execute")
    def record(_conn, _cursor, statement, params, *_args):
        values = params.values() if isinstance(params, dict) else params
        relevant = "agent_runs" in statement if siblings is None else siblings.issubset(values)
        if relevant and statement.startswith(prefix):
            statements.append(statement)

    return statements


@pytest.mark.parametrize("count", [3, 201])
def test_timing_fence_refreshes_locked_children_in_one_batch(admission_sessions, mocker, count):
    from app.application.agent_orchestrator import run_record_mapping
    from app.application.agent_orchestrator.run_models import AgentRun

    repo = SQLAlchemyAgentRunRepository(session_factory=admission_sessions)
    parent = AgentRun(user_id="owner", message="parent")
    children = [
        repo.save(AgentRun(run_id=f"timed-{i:03}", user_id="owner", message=str(i)))
        for i in range(count)
    ]
    snapshots = {child.run_id: child.to_dict() for child in reversed(children)}
    with budget.time_budget_write(parent.run_id), admission_sessions() as db:
        budget._time_reads(parent.run_id)["children"].update(snapshots)
        last = db.get(AgentRunRecord, children[-1].run_id)
        statements = _watch_sql(db.connection())
        decode = mocker.spy(run_record_mapping, "_record_to_run")
        sqlite = db.get_bind().dialect.name == "sqlite"
        if sqlite:
            connection = db.connection().connection.driver_connection
            before = connection.total_changes
        assert budget.fence_time_observations(db, parent)
        assert decode.call_count == 0
        assert sum(sql.startswith("SELECT") for sql in statements) == (count + 199) // 200
        if sqlite:
            assert statements[0].startswith("UPDATE") and connection.total_changes == before + 1
        else:
            assert all("FOR NO KEY UPDATE" in sql for sql in statements)
        last.payload_json = " " + last.payload_json
        db.flush()
        assert budget.fence_time_observations(db, parent) and decode.call_count == 1
        last.payload_json = json.dumps({**snapshots[last.run_id], "user_id": "other"})
        db.flush()
        assert not budget.fence_time_observations(db, parent)
        db.execute(
            update(AgentRunRecord)
            .where(AgentRunRecord.run_id == last.run_id)
            .values(payload_json="{}")
            .execution_options(synchronize_session=False)
        )
        assert last.payload_json != "{}"
        assert not budget.fence_time_observations(db, parent)
        assert last.payload_json == "{}"
        db.delete(last)
        db.flush()
        assert not budget.fence_time_observations(db, parent)


@pytest.mark.parametrize("extra", [None, float("nan"), "\ud800"])
def test_run_payload_preserves_numeric_identity_and_historical_values(extra):
    from app.application.agent_orchestrator.run_record_mapping import _record_to_run

    data = {"item": 2**64 + 1, "amount": 1.0000000000000002, "legacy": extra}
    row = _row("original", data)
    decoded = _record_to_run(row)
    assert decoded.metadata == json.loads(row.payload_json)["metadata"]
    assert type(decoded.metadata["item"]) is int and decoded.metadata["item"] == data["item"]
    row.payload_json += " trailing"
    assert _record_to_run(row) is None


def _timed_rows(sessions, ids, receipt_size=0):
    AgentRunRecord.__table__.create(sessions.kw["bind"])
    calls = {key: {"child_task_id": key, "child_run_id": key} for key in ids}
    metadata = {"runtime_config": {"max_active_seconds": 60}, "calls": calls}
    with sessions.begin() as db:
        db.add(_row("parent", {"runtime_type": "xiaox", "xiaox_runtime": metadata}))
        for key in ids:
            db.add(_row(key, {
                "receipt": "x" * receipt_size,
                "runtime_context": {"task_id": key, "parent_run_id": "parent"},
                "execution": {"active_time": {
                    "version": 1, "parent_call_id": key, "parent_run_id": "parent",
                    "segments": [{"attempt": 1, "started_at": 0, "observed_at": 2, "finished_at": 2}],
                }},
            }))
    return metadata


@pytest.mark.parametrize("size", [0, 230_000])
def test_clock_reads_every_payload_but_decodes_only_changes_per_call(admission_sessions, mocker, size):
    metadata = _timed_rows(admission_sessions, ["first", "last"], size)
    repo = SQLAlchemyAgentRunRepository(session_factory=admission_sessions, auto_create=False)
    parent = repo.get("parent")
    calls = metadata["calls"]
    decode = mocker.spy(repo, "_record_to_run")

    def fold():
        with budget.time_budget_write(parent.run_id):
            budget.fold_runtime_time(repo, parent, metadata)
            return budget._time_reads(parent.run_id)["children"]

    with budget.time_decode_scope():
        captured = copy_context()
        assert fold() == fold() and decode.call_count == 2
        calls["first"]["child_task_id"] = "wrong"
        with pytest.raises(XiaoxBindingError, match="归属"):
            fold()
        calls["first"]["child_task_id"] = "first"
        # Ordinary callers own independent mutable records.
        repo.get_many(["first"])["first"].metadata.clear()
        assert len(fold()) == 2 and decode.call_count == 3
    assert len(captured.run(fold)) == 2 and decode.call_count == 5
    with budget.time_decode_scope():
        assert len(fold()) == 2 and decode.call_count == 7
        # Receipt verification must never borrow a private cost/clock record.
        budget._child_reader(repo, list(calls))("last").metadata.clear()
        assert len(fold()) == 2 and decode.call_count == 9
        with admission_sessions.begin() as db:
            row = db.get(AgentRunRecord, "last")
            original = row.payload_json
            row.payload_json = original.replace('"user_id": "owner"', '"user_id": "other"')
            assert original != row.payload_json and len(original) == len(row.payload_json)
        assert budget._child_reader(repo, list(calls), budget_only=True)("last").user_id == "other"
        with pytest.raises(XiaoxBindingError, match="归属"):
            fold()
        with admission_sessions.begin() as db:
            db.delete(db.get(AgentRunRecord, "last"))
        assert budget._child_reader(repo, list(calls), budget_only=True)("last") is None
        with pytest.raises(XiaoxBindingError, match="归属"):
            fold()


def test_timed_customer_queries_reread_cost_without_redecoding_siblings(
    admission_sessions, trusted_actor, monkeypatch, tmp_path, mocker
):
    from tests.test_application.test_xiaox_plan_revisions import _time_budget_bridge

    setup = _time_budget_bridge(trusted_actor, monkeypatch, tmp_path, ledger_factory=admission_sessions)
    invoke, token = setup.bridge.invoke, setup.grant.mcp_token
    action = {"tool_id": "customers", "action": "query"}
    action["schema_digest"] = invoke(token, "capability_describe", action)["capability"]["schema_digest"]

    def query(name):
        result = invoke(token, "execute_action", dict(action, call_id=name, params={"keyword": name}))
        assert result["verified"]
        return result["run_id"]

    siblings = {query("lookup"), query("refine")}
    decode = mocker.spy(setup.store.repository, "_record_to_run")
    batches = _watch_sql(admission_sessions.kw["bind"], prefix="SELECT", siblings=siblings)
    query("finish")
    rows = [call.args[0] for call in decode.call_args_list if isinstance(call.args[0], Row)]
    observed = [row.run_id for row in rows if row.run_id in siblings]
    assert len(batches) >= 2
    assert sorted(observed) == sorted(siblings)


def test_lease_settlement_rereads_all_closed_intervals_in_ordered_batches(admission_sessions):
    _timed_rows(admission_sessions, [f"child-{i:03}" for i in reversed(range(201))])
    current = SimpleNamespace(run_id="parent", lease_owner="worker", user_id="owner", tenant_id="")
    with admission_sessions.begin() as db:
        reads = _watch_sql(db.connection(), prefix="SELECT")
        assert not budget.observe_queue_time(db, current, now="unused")
        assert len(reads) == 5
        if db.get_bind().dialect.name == "postgresql":
            assert sum("FOR UPDATE" in query for query in reads) == 2
            with admission_sessions() as other:
                available = other.query(AgentRunRecord).with_for_update(skip_locked=True).all()
                assert [row.run_id for row in available] == ["parent"]
