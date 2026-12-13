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
