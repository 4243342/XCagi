"""Shared assertions for both dispatcher environments. Fixtures stay on each test."""

from __future__ import annotations

import threading
import time

import pytest

from app.application.agent_orchestrator import AgentOrchestrator, InMemoryAgentRunRepository
from app.application.agent_orchestrator.run_models import AgentRun, AgentStep, ToolCall
from app.application.agent_orchestrator.task_dispatcher import AgentTaskDispatcher
from app.application.agent_orchestrator.task_execution_repository import (
    InMemoryTaskExecutionRepository,
)
from app.application.workflow.workflow_types import PlanGraph, WorkflowNode, plan_to_dict


def _orchestrator_factory(repository, executor):
    orchestrator = AgentOrchestrator(repository=repository, tool_executor=executor)
    orchestrator._record_tool_usage_entry = lambda *_args, **_kwargs: True
    return orchestrator


def _wait_until(predicate, *, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def _startup_failure_details(repository, runs):
    import json
    import sys
    import traceback

    frames = sys._current_frames()
    details = {
        "runs": [
            {
                "status": saved.status,
                "error": saved.error,
                "steps": [(step.status, step.error) for step in saved.steps],
            }
            for original in runs
            if (saved := repository.get(original.run_id)) is not None
        ],
        "task_stacks": {
            thread.name: [
                f"{entry.filename}:{entry.lineno} {entry.name}"
                for entry in traceback.extract_stack(frames[thread.ident])[-16:]
            ]
            for thread in threading.enumerate()
            if thread.name.startswith("agent-task-") and thread.ident in frames
        },
    }
    print("TASK_START_DIAGNOSTIC=" + json.dumps(details))
    return details


def check_worker_yield_preserves_unfinished_receipts(
    _queued_run, actor, status, tool, output, expected
):
    from types import SimpleNamespace

    repository = InMemoryAgentRunRepository()
    queue = InMemoryTaskExecutionRepository()
    run = _queued_run(actor, "yield-state")
    repository.save(run)
    queue.enqueue(run)
    claim = queue.claim("worker", lease_seconds=30)
    run.status = status
    run.steps[0].tool_id = tool
    run.steps[0].status = "waiting_user" if status == "waiting_user" else status
    run.steps[0].output = output
    dispatcher = AgentTaskDispatcher(
        execution_repository=queue,
        run_repository=repository,
        orchestrator_factory=lambda _: SimpleNamespace(
            execute_dispatched_run=lambda *_args, **_kwargs: run
        ),
    )
    dispatcher._execute_claim(claim, "worker")
    stored = queue.get(run.run_id)
    assert stored.state == expected
    assert not stored.finished_at
    assert queue.claim("another-worker", lease_seconds=30) is None


def check_real_step_preserves_accepted_wait_without_inventing_unknown(_queued_run, actor, state):
    from types import SimpleNamespace

    calls = []
    output = {
        "success": False,
        "execution_state": state,
        "execution_accepted": True,
        "retryable": False,
        "task_id": "original-child",
        "approval_request_id": "original-approval",
    }

    def execute(step, *, runtime_context):
        calls.append(runtime_context["idempotency_key"])
        return dict(output)

    repository = InMemoryAgentRunRepository()
    queue = InMemoryTaskExecutionRepository()
    run = _queued_run(actor, f"accepted-{state}")
    repository.save(run)
    queue.enqueue(run)
    claim = queue.claim("worker", lease_seconds=30)
    dispatcher = AgentTaskDispatcher(
        execution_repository=queue,
        run_repository=repository,
        orchestrator_factory=lambda repo: _orchestrator_factory(
            repo, SimpleNamespace(execute=execute)
        ),
    )
    dispatcher._execute_claim(claim, "worker")
    saved = repository.get(run.run_id)
    uncertain = state in {"unknown", "timeout", "timed_out"}
    assert queue.get(run.run_id).state == ("unknown" if uncertain else state)
    assert saved.steps[0].output["execution_state"] == state
    assert saved.steps[0].output["approval_request_id"] == "original-approval"
    assert saved.steps[0].output["task_id"] == "original-child"
    assert bool(saved.steps[0].output.get("reconciliation_required")) is uncertain
    assert (
        saved.metadata.get("recovery", {}).get("state") == "manual_reconciliation_required"
    ) is uncertain
    assert len(calls) == 1
    assert queue.claim("another-worker", lease_seconds=30) is None


def check_xiaox_queue_outcome_preserves_receipt_state(receipt, expected):
    from app.application.agent_orchestrator.task_execution_models import xiaox_queue_outcome

    assert xiaox_queue_outcome(receipt) == expected


def _assert_time_ledger_dialect(setup, request):
    selected = request.node.callspec.params["admission_sessions"]
    expected = "postgresql" if selected == "postgres" else "sqlite"
    with setup.store.repository.transaction(read_only=True) as db:
        assert db.get_bind().dialect.name == expected
    # The authenticated actor and its real host permissions keep their original
    # SQLite isolation even while task/queue transactions exercise PostgreSQL.
    with setup.actor.factory() as db:
        assert db.get_bind().dialect.name == "sqlite"


def _admit_deferred_timed_child(setup, monkeypatch, *, call_id="deferred-read"):
    from tests.fixtures.xiaox_goal_review import freeze_inventory
    from tests.test_application.test_xiaox_tools import _invoke

    if not setup.store.get(setup.run.run_id).run.metadata.get("runtime_goal_inventory_task"):
        setup.store.update(
            setup.run.run_id,
            lambda parent, _metadata: freeze_inventory(
                parent, [{"source": parent.message, "kind": "read"}]
            ),
        )
    # Defer the synchronous dispatch only. Admission, frozen plan, call identity
    # and queue are the original product paths; no business result is fabricated.
    with monkeypatch.context() as pending:
        pending.setattr(
            setup.bridge.orchestrator,
            "execute_dispatched_run",
            setup.store.repository.get,
        )
        receipt = _invoke(
            setup.bridge,
            setup.grant.mcp_token,
            "execute_action",
            {
                "tool_id": "customers",
                "action": "query",
                "params": {"keyword": call_id},
                "call_id": call_id,
            },
        )
    child = setup.store.repository.get(receipt["run_id"])
    assert child.tool_calls == []
    assert not ((child.metadata.get("execution") or {}).get("active_time") or {}).get("segments")
    return child


def _start_original_timed_attempt(repository, queue, child, *, owner, lease_seconds=6.0):
    import copy

    from app.application.agent_orchestrator.business_write_guard import worker_claim_scope
    from app.application.agent_orchestrator.run_models import utc_now_iso
    from app.application.agent_orchestrator.worker_repository import ClaimedRunRepository
    from app.application.agent_runtime.verification_budget import (
        start_child_time,
        time_budget_write,
    )

    queue.enqueue(child, requested_by=child.user_id)
    claim = queue.claim(owner, lease_seconds=lease_seconds, run_id=child.run_id)
    assert claim is not None
    candidate = copy.deepcopy(repository.get(child.run_id))
    previous = copy.deepcopy(candidate)
    candidate.status = "running"
    candidate.metadata.setdefault("execution", {}).update(state="active", started_at=utc_now_iso())
    guarded = ClaimedRunRepository(repository, claim, owner)
    with worker_claim_scope(repository, claim, owner), time_budget_write(child.run_id):
        deadline = start_child_time(guarded, candidate)
        assert guarded.save_if_unchanged(candidate, previous)
    return claim, deadline


def check_restart_retains_measured_child_time_and_reserves_unconfirmed_lease_tail(
    trusted_actor, monkeypatch, tmp_path, admission_sessions, request
):
    import copy

    from app.application.agent_orchestrator.business_write_guard import worker_claim_scope
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_orchestrator.task_execution_sql_repository import (
        SQLAlchemyTaskExecutionRepository,
    )
    from app.application.agent_orchestrator.worker_repository import (
        ClaimedRunRepository,
        WorkerLeaseLost,
    )
    from app.application.agent_runtime.verification_budget import (
        finish_child_time,
        runtime_time_remaining,
        start_child_time,
        time_budget_write,
    )
    from app.infrastructure.xiaox.binding import XiaoxBindingError, XiaoxBindingStore
    from tests.test_application.test_xiaox_plan_revisions import (
        _controlled_runtime_clock,
        _time_budget_bridge,
    )

    clock = _controlled_runtime_clock(monkeypatch)
    started = clock[0]
    setup = _time_budget_bridge(
        trusted_actor, monkeypatch, tmp_path, ledger_factory=admission_sessions
    )
    _assert_time_ledger_dialect(setup, request)
    child = _admit_deferred_timed_child(setup, monkeypatch)
    repository = setup.store.repository
    queue = SQLAlchemyTaskExecutionRepository(session_factory=admission_sessions)
    first, deadline = _start_original_timed_attempt(
        repository, queue, child, owner="crashed-worker"
    )
    assert deadline == started + 30.0
    stale = repository.get(child.run_id)
    clock[0] += 4.0
    assert queue.heartbeat(
        child.run_id, "crashed-worker", execution_count=first.execution_count, lease_seconds=4.0
    )
    observed = setup.store.reconcile_active_time(setup.run.run_id)
    assert observed.metadata["active_seconds"] == 4.0
    assert observed.metadata["active_reserved_seconds"] == 0.0

    # The process does not report a finish. Reclaiming a lease cannot prove the
    # already-started invocation stopped at lease expiry rather than its deadline.
    clock[0] = started + 10.0
    reopened = SQLAlchemyAgentRunRepository(session_factory=admission_sessions, auto_create=False)
    recovered_queue = SQLAlchemyTaskExecutionRepository(session_factory=admission_sessions)
    replacement = recovered_queue.claim(
        "replacement-worker", lease_seconds=90.0, run_id=child.run_id
    )
    assert replacement is not None and replacement.execution_count == first.execution_count + 1
    store = XiaoxBindingStore(reopened)
    frozen = store.reconcile_active_time(setup.run.run_id)
    assert frozen.metadata["active_seconds"] == 4.0
    assert frozen.metadata["active_reserved_seconds"] == 26.0
    assert runtime_time_remaining(frozen.run, frozen.metadata) == 0.0
    assert runtime_time_remaining(frozen.run, frozen.metadata, verification=True) == 10.0
    pending = frozen.metadata["active_budget"]["unconfirmed"]
    assert list(pending) == [f"{child.run_id}:1"]
    assert pending[f"{child.run_id}:1"] == {
        "start": started + 4.0,
        "end": deadline,
        "state": "lease_tail_unknown",
    }
    current = reopened.get(child.run_id)
    assert current.tool_calls == []
    with worker_claim_scope(reopened, replacement, "replacement-worker"):
        with time_budget_write(child.run_id), pytest.raises(XiaoxBindingError) as error:
            start_child_time(
                ClaimedRunRepository(reopened, replacement, "replacement-worker"),
                copy.deepcopy(current),
            )
    assert error.value.code == "runtime_budget_exhausted"
    assert reopened.get(child.run_id).to_dict() == current.to_dict()

    assert not recovered_queue.heartbeat(
        child.run_id, "crashed-worker", execution_count=first.execution_count, lease_seconds=90.0
    )
    assert (
        recovered_queue.finish(
            child.run_id, "crashed-worker", "failed", execution_count=first.execution_count
        )
        is None
    )
    with worker_claim_scope(reopened, first, "crashed-worker"), time_budget_write(child.run_id):
        with pytest.raises(WorkerLeaseLost):
            finish_child_time(stale)
            ClaimedRunRepository(reopened, first, "crashed-worker").save(stale)

    changed = copy.deepcopy(frozen.run)
    changed.metadata["xiaox_runtime"]["active_budget"]["unconfirmed"] = {}
    with pytest.raises(ValueError):
        reopened.save(changed)
    for _ in range(2):
        durable = store.reconcile_active_time(setup.run.run_id)
        assert durable.metadata["active_seconds"] == 4.0
        assert durable.metadata["active_reserved_seconds"] == 26.0
        assert durable.metadata["active_budget"]["unconfirmed"] == pending
    assert reopened.get(child.run_id).tool_calls == []


def check_unrelated_live_worker_cannot_supply_child_time_authority(
    _queued_run, trusted_actor, monkeypatch, tmp_path, admission_sessions, request
):
    import copy

    from app.application.agent_orchestrator.business_write_guard import worker_claim_scope
    from app.application.agent_orchestrator.task_execution_sql_repository import (
        SQLAlchemyTaskExecutionRepository,
    )
    from app.application.agent_runtime.verification_budget import (
        start_child_time,
        time_budget_write,
    )
    from app.infrastructure.xiaox.binding import XiaoxBindingError
    from tests.test_application.test_xiaox_plan_revisions import (
        _controlled_runtime_clock,
        _time_budget_bridge,
    )

    _controlled_runtime_clock(monkeypatch)
    setup = _time_budget_bridge(
        trusted_actor, monkeypatch, tmp_path, ledger_factory=admission_sessions
    )
    _assert_time_ledger_dialect(setup, request)
    child = _admit_deferred_timed_child(setup, monkeypatch)
    original = setup.store.repository.get(child.run_id).to_dict()
    unrelated = _queued_run(setup.actor, "different-root-same-owner")
    setup.store.repository.save(unrelated)
    queue = SQLAlchemyTaskExecutionRepository(session_factory=admission_sessions)
    queue.enqueue(unrelated, requested_by=unrelated.user_id)
    claim = queue.claim("other-root-worker", lease_seconds=60.0, run_id=unrelated.run_id)
    assert claim is not None
    with worker_claim_scope(setup.store.repository, claim, "other-root-worker"):
        with time_budget_write(child.run_id), pytest.raises(XiaoxBindingError) as error:
            start_child_time(setup.store.repository, copy.deepcopy(child))
    assert error.value.code == "evidence_mismatch"
    assert setup.store.repository.get(child.run_id).to_dict() == original
    parent = setup.store.get(setup.run.run_id)
    assert parent.metadata["active_seconds"] == 0.0
    assert parent.metadata["active_reserved_seconds"] == 0.0


def check_parent_time_fold_retries_a_child_finish_between_snapshot_and_queue_read(
    trusted_actor, monkeypatch, tmp_path, admission_sessions, request
):
    from app.application.agent_orchestrator.business_write_guard import worker_claim_scope
    from app.application.agent_orchestrator.run_models import utc_now_iso
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_orchestrator.task_execution_sql_repository import (
        SQLAlchemyTaskExecutionRepository,
    )
    from app.application.agent_orchestrator.worker_repository import ClaimedRunRepository
    from app.application.agent_runtime.verification_budget import (
        finish_child_time,
        time_budget_write,
    )
    from tests.test_application.test_xiaox_plan_revisions import (
        _controlled_runtime_clock,
        _time_budget_bridge,
    )

    clock = _controlled_runtime_clock(monkeypatch)
    started = clock[0]
    setup = _time_budget_bridge(
        trusted_actor, monkeypatch, tmp_path, ledger_factory=admission_sessions
    )
    _assert_time_ledger_dialect(setup, request)
    child = _admit_deferred_timed_child(setup, monkeypatch)
    repository = setup.store.repository
    queue = SQLAlchemyTaskExecutionRepository(session_factory=admission_sessions)
    claim, _deadline = _start_original_timed_attempt(
        repository, queue, child, owner="finishing-worker", lease_seconds=60.0
    )
    original_get = repository.get
    interleaved = []

    def get_then_finish(run_id):
        snapshot = original_get(run_id)
        if run_id == child.run_id and not interleaved:
            interleaved.append(True)
            fresh = SQLAlchemyAgentRunRepository(
                session_factory=admission_sessions, auto_create=False
            )
            finished = fresh.get(child.run_id)
            clock[0] = started + 5.0
            finished.metadata["execution"].update(state="idle", finished_at=utc_now_iso())
            with worker_claim_scope(fresh, claim, "finishing-worker"):
                with time_budget_write(child.run_id):
                    finish_child_time(finished)
                    ClaimedRunRepository(fresh, claim, "finishing-worker").save(finished)
            # The queue can heartbeat while the worker settles its ended attempt.
            # That later heartbeat must not lengthen the already-finished child.
            clock[0] = started + 8.0
            assert queue.heartbeat(
                child.run_id,
                "finishing-worker",
                execution_count=claim.execution_count,
                lease_seconds=60.0,
            )
        return snapshot

    monkeypatch.setattr(repository, "get", get_then_finish)
    settled = setup.store.reconcile_active_time(setup.run.run_id)
    assert interleaved == [True]
    assert settled.metadata["active_seconds"] == 5.0
    assert settled.metadata["active_reserved_seconds"] == 0.0
    assert settled.metadata["active_budget"]["measured"] == [[started, started + 5.0]]
    assert settled.metadata["active_budget"]["unconfirmed"] == {}
    saved = original_get(child.run_id)
    assert saved.metadata["execution"]["active_time"]["segments"][0]["finished_at"] == started + 5.0
