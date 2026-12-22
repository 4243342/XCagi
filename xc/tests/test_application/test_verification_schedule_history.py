"""A damaged review schedule must not hide an unrelated due checkpoint."""

import json

import pytest

from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_runtime import goal_verification_task as checkpoint
from app.application.agent_runtime.goal_admission import INVENTORY_KEY
from app.application.agent_runtime.verification_budget import JOB_KEY
from app.db.models.agent import AgentRunRecord
from app.infrastructure.xiaox.binding import XiaoxBindingStore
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
            db.add(
                AgentRunRecord(
                    run_id=f"run-{i}",
                    user_id="original",
                    message="original",
                    intent="xiaox.runtime",
                    status="blocked",
                    payload_json=json.dumps({"metadata": metadata}),
                    created_at="2026-01-01T00:00:00Z",
                    updated_at="2026-01-01T00:00:00Z",
                )
            )
    cursor = {}
    assert (
        checkpoint.enqueue_pending_goal_verifications(repository=repository, cursor=cursor, limit=1)
        == 0
    )
    assert cursor["run_id"] == "run-8"
    with sessions() as db:
        for i, value in enumerate(values):
            saved = db.get(AgentRunRecord, f"run-{i}")
            assert json.loads(saved.payload_json)["metadata"][JOB_KEY][field] == value


def test_invalid_schedule_never_authorizes_review(review_task):
    state = review_task
    _finish(state, _review(state, status="unavailable", error_code="goal_verification_timeout"))
    run = state.repository.get(state.run_id)
    job = run.metadata[JOB_KEY]
    job["next_attempt_at"] = 0
    assert checkpoint.resumable_verification(run, [])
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
    assert checkpoint.enqueue_pending_goal_verifications(repository=state.repository) == 1
    assert checkpoint.enqueue_pending_goal_verifications(repository=state.repository) == 0
    saved = state.drain(state.parent_id)
    assert saved.final_output["xiaox_result"]["business_completed"] is True
    assert len(state.transports) == len(state.model_requests) == len(state.dispatches) == 1
    assert store.receipt_snapshot(state.parent_id) == state.original_rows


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("runtime_context", ["bad"]),
        ("_xiaox_input_data", ["bad"]),
        ("_xiaox_history", {"bad": "history"}),
        ("_xiaox_history", [None]),
        ("verification_budget", []),
        ("active_budget", ["bad"]),
        ("active_budget", {"version": 1}),
        (
            "active_budget",
            {
                "version": 1,
                "initial_seconds": 0,
                "limit": 60,
                "verification_seconds": 10,
                "measured": [[0, 10**400]],
                "unconfirmed": {},
            },
        ),
        ("runtime_config", ["bad"]),
        ("runtime_config", {"max_active_seconds": 10**400}),
        ("_xiaox_history", [{"role": [], "content": "bad"}]),
        ("runtime_requests", []),
        ("runtime_requests", 7),
        ("xiaox_result", ["invalid"]),
        ("xiaox_result", {"pending_model_checkpoint": []}),
        ("calls", []),
        ("calls", {"old": {"child_task_id": "child", "created_at": 42}}),
        ("calls", {"old": {"child_task_id": " "}}),
        ("calls", {"old": None}),
        ("calls", {"old": {}}),
        ("calls", {"old": {"child_task_id": []}}),
        ("model_requests", []),
        ("model_requests", {"original": None}),
        ("model_requests", {"original": {"state": []}}),
        ("model_requests", {"original": {"state": "invalid"}}),
        ("model_requests", {"original": {}}),
    ],
)
def test_damaged_review_receipts_are_preserved(review_task, runtime_entry, field, value):
    state = review_task
    _finish(state, _review(state, status="unavailable", error_code="goal_verification_timeout"))

    def block(run, _metadata):
        run.final_output["xiaox_result"] = {"ok": False, "retryable": True}
        run.status = "blocked"
        run.metadata[JOB_KEY]["next_attempt_at"] = 0

    state.store.update(state.run_id, block)
    state.store.close(state.run_id, "goal_verification_timeout", generation=state.generation)
    with state.actor.factory.begin() as db:
        row = db.get(AgentRunRecord, state.run_id)
        original = row.payload_json
        data = json.loads(original)
        if field in ("runtime_requests", "runtime_context", "_xiaox_input_data", "_xiaox_history"):
            data["metadata"][field] = value
        elif field == "xiaox_result":
            data["final_output"][field] = value
        else:
            data["metadata"]["xiaox_runtime"][field] = value
        damaged = row.payload_json = json.dumps(data)

    damaged_run = state.repository.get(state.run_id)
    if field in (
        "model_requests",
        "calls",
        "runtime_context",
        "_xiaox_history",
        "verification_budget",
        "runtime_config",
    ):
        assert not checkpoint.resumable_verification(damaged_run, [])
    cursor = {}
    assert (
        checkpoint.enqueue_pending_goal_verifications(repository=state.repository, cursor=cursor)
        == 0
    )
    assert cursor["run_id"] == state.run_id
    with state.actor.factory.begin() as db:
        row = db.get(AgentRunRecord, state.run_id)
        assert row.payload_json == damaged
        row.payload_json = original
    assert checkpoint.enqueue_pending_goal_verifications(repository=state.repository) == 1
    assert checkpoint.enqueue_pending_goal_verifications(repository=state.repository) == 0


@pytest.mark.parametrize(
    "damage", ["call", "progress", "reports", "review", "context", "budget", "history"]
)
def test_bad_call_does_not_block_another_original_review(
    pending_business_review, review_task, monkeypatch, damage
):
    state = pending_business_review
    stale = review_task
    _finish(stale, _review(stale, status="unavailable", error_code="goal_verification_timeout"))
    stale.store.close(stale.run_id, "goal_verification_timeout", generation=stale.generation)
    with stale.actor.factory.begin() as db:
        row = db.get(AgentRunRecord, stale.run_id)
        data = json.loads(row.payload_json)
        data["status"] = row.status = "blocked"
        data["metadata"][JOB_KEY]["next_attempt_at"] = 0
        runtime = data["metadata"]["xiaox_runtime"]
        job = data["metadata"][JOB_KEY]
        if damage == "call":
            runtime["calls"] = {"original": None}
        elif damage == "context":
            data["metadata"]["runtime_context"] = ["bad"]
        elif damage == "budget":
            runtime["active_budget"] = {"version": 1, "measured": [[0, 10**400]]}
        elif damage == "history":
            data["metadata"]["_xiaox_history"] = [{"role": [], "content": "bad"}]
        elif damage == "review":
            job["state"] = "needs_work"
            data["metadata"]["runtime_goal_verification"] = ["unreadable"]
        else:
            runtime["verification_budget"] = {"model_calls": 0, "per_call_cost_units": 1}
            if damage == "progress":
                job["progress"] = ["unreadable"]
            else:
                job["batch_checkpoint"] = {"reports": 1, "batch_count": 1}
        damaged = row.payload_json = json.dumps(data)

    _make_due(state)
    _forbid_execution(monkeypatch)
    cursor = {}
    assert (
        checkpoint.enqueue_pending_goal_verifications(
            repository=state.repository, cursor=cursor, limit=2
        )
        == 1
    )
    assert cursor["run_id"] == state.parent_id
    assert checkpoint.enqueue_pending_goal_verifications(repository=state.repository) == 0
    saved = state.drain(state.parent_id)
    assert saved.final_output["xiaox_result"]["business_completed"] is True
    assert len(state.transports) == len(state.model_requests) == len(state.dispatches) == 1
    with state.actor.factory() as db:
        assert db.get(AgentRunRecord, stale.run_id).payload_json == damaged


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("progress", []),
        ("progress", None),
        ("state", ["pending"]),
        ("batch_checkpoint", ["invalid"]),
        ("batch_checkpoint", {"batch_count": 1, "reports": "x"}),
        ("batch_checkpoint", {"batch_count": 1, "reports": [None]}),
        ("batch_checkpoint", {"batch_count": True, "reports": []}),
        ("batch_checkpoint", {"batch_count": 1, "reports": [{}, {}]}),
    ],
)
def test_invalid_review_progress_cannot_admit_a_new_attempt(review_task, field, value):
    state = review_task
    _finish(state, _review(state, status="unavailable", error_code="goal_verification_timeout"))
    run = state.repository.get(state.run_id)
    job = run.metadata[JOB_KEY]
    job["next_attempt_at"] = 0
    assert checkpoint.resumable_verification(run, [])
    job[field] = value
    assert not checkpoint.resumable_verification(run, [], respect_backoff=False)


def test_timing_fence_refreshes_locked_children_in_one_batch(admission_sessions, mocker):
    from sqlalchemy import event, update

    from app.application.agent_orchestrator import run_record_mapping
    from app.application.agent_orchestrator.run_models import AgentRun
    from app.application.agent_runtime import verification_budget as budget

    repo = SQLAlchemyAgentRunRepository(session_factory=admission_sessions)
    parent = AgentRun(user_id="owner", message="parent")
    children = [repo.save(AgentRun(user_id="owner", message=str(i))) for i in range(3)]
    snapshots = {child.run_id: child.to_dict() for child in reversed(children)}
    with budget.time_budget_write(parent.run_id), admission_sessions() as db:
        budget._time_reads(parent.run_id)["children"].update(snapshots)
        last = db.get(AgentRunRecord, children[-1].run_id)
        statements = []

        @event.listens_for(db.connection(), "before_cursor_execute")
        def record(_conn, _cursor, statement, *_args):
            if "agent_runs" in statement:
                statements.append(statement)

        decode = mocker.spy(run_record_mapping, "_record_to_run")
        assert budget.fence_time_observations(db, parent)
        assert decode.call_count == 0
        assert sum(sql.startswith("SELECT") for sql in statements) == 1
        if db.get_bind().dialect.name == "postgresql":
            assert "FOR NO KEY UPDATE" in statements[0]
        else:
            assert statements[0].startswith("UPDATE")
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
        db.delete(last)
        db.flush()
        assert not budget.fence_time_observations(db, parent)
