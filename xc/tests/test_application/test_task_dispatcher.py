from __future__ import annotations

import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor

import pytest

from app.application.agent_orchestrator import AgentOrchestrator, InMemoryAgentRunRepository
from app.application.agent_orchestrator.run_models import AgentRun, AgentStep, ToolCall
from app.application.agent_orchestrator.task_dispatcher import AgentTaskDispatcher
from app.application.agent_orchestrator.task_execution_repository import (
    InMemoryTaskExecutionRepository,
)
from app.application.workflow.workflow_types import PlanGraph, WorkflowNode, plan_to_dict
from tests.fixtures import dispatcher_scenarios as scenarios
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.test_application.test_agent_task_admission import (
    admission_sessions as admission_sessions,
)


@pytest.fixture
def actor(trusted_actor, monkeypatch):
    from app.utils.resilience import rate_limiter

    # Fault injections retain the real circuit within a test, without poisoning
    # an unrelated task in the next test's separate host database.
    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    monkeypatch.setattr(rate_limiter, "_tool_breakers", OrderedDict())
    principal = trusted_actor(permissions=["customer.view", "business_db.read"])
    monkeypatch.setattr(
        "app.application.customer_app_service.get_customers_session", principal.factory
    )
    return principal


def _queued_run(actor, task_id: str, *, idempotent: bool = True) -> AgentRun:
    run = AgentRun(user_id=str(actor.user_id), message=task_id, status="queued")
    run.metadata["runtime_context"] = dict(actor.context)
    run.metadata["task_context"] = {"task_id": task_id, "attempt": 1}
    run.steps.append(
        AgentStep(
            node_id="query",
            tool_id="business_db",
            action="read",
            params={"entity": "customers"},
            risk="low" if idempotent else "high",
            idempotent=idempotent,
        )
    )
    run.metadata["plan"] = plan_to_dict(
        PlanGraph(
            plan_id=task_id,
            intent="customers_query",
            nodes=[
                WorkflowNode(
                    node_id="query",
                    tool_id="business_db",
                    action="read",
                    params={"entity": "customers"},
                    risk="low",
                    idempotent=True,
                )
            ],
        )
    )
    return run


def test_dispatcher_rejects_missing_persisted_plan(actor):
    repository = InMemoryAgentRunRepository()
    executor = _ConcurrentExecutor()
    run = _queued_run(actor, "missing-plan")
    run.metadata.pop("plan")
    repository.save(run)
    blocked = scenarios._orchestrator_factory(repository, executor).execute_dispatched_run(run.run_id)
    assert blocked.status == "blocked"
    assert "计划图缺失" in blocked.error
    assert executor.contexts == []


@pytest.fixture
def plan_admission(actor):
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_orchestrator.task_execution_sql_repository import (
        SQLAlchemyTaskExecutionRepository,
    )
    from app.application.workflow.workflow_types import plan_from_dict

    repo = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
    queue = SQLAlchemyTaskExecutionRepository(session_factory=actor.factory)
    service = AgentOrchestrator(repository=repo)

    def submit(task_id, *, enqueue=True, persist=True):
        plan = plan_from_dict(_queued_run(actor, task_id).metadata["plan"])
        return service.start_run_from_plan(
            user_id=str(actor.user_id),
            message=task_id,
            plan=plan,
            runtime_context=actor.context,
            auto_execute=False,
            persist=persist,
            execution_queue=queue if enqueue else None,
        )

    return submit, repo, queue


@pytest.mark.parametrize("status", ["planning", "running", "retrying", "unknown", "paused"])
def test_plan_admission_cannot_requeue_an_existing_attempt(plan_admission, status):
    submit, repo, queue = plan_admission
    run = submit("existing-attempt", enqueue=False, persist=False)
    run.status = status
    previous = repo.save(run)
    assert submit("existing-attempt").to_dict() == previous.to_dict()
    assert repo.get(run.run_id).to_dict() == previous.to_dict()
    assert queue.get(run.run_id) is None


def test_plan_admission_is_idempotent_and_loses_to_concurrent_cancel(plan_admission, monkeypatch):
    submit, repo, queue = plan_admission
    first = submit("enqueue-once")
    execution = queue.get(first.run_id)
    assert execution is not None and execution.state == "queued"
    assert submit("enqueue-once").to_dict() == first.to_dict()
    assert queue.get(first.run_id) == execution
    assert sum(event.event_type == "task.queued" for event in first.events) == 1

    other = submit("cancel-before-admission", enqueue=False, persist=False)
    create = repo.create_task_run

    def cancel_before_insert(candidate, **kwargs):
        other.status = "cancelled"
        repo.save(other)
        return create(candidate, **kwargs)

    monkeypatch.setattr(repo, "create_task_run", cancel_before_insert)
    stopped = submit("cancel-before-admission")
    assert stopped.status == "cancelled"
    assert "dispatch" not in stopped.metadata
    assert not any(event.event_type == "task.queued" for event in stopped.events)
    assert queue.get(stopped.run_id) is None


class _ConcurrentExecutor:
    def __init__(self) -> None:
        self.release = threading.Event()
        self.two_started = threading.Event()
        self._lock = threading.Lock()
        self.active = 0
        self.max_active = 0
        self.contexts: list[dict[str, object]] = []

    def execute(self, _step, *, runtime_context):
        with self._lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            self.contexts.append(dict(runtime_context))
            if self.active == 2:
                self.two_started.set()
        assert self.release.wait(timeout=30), "test did not release the concurrent executors"
        with self._lock:
            self.active -= 1
        raw = {"success": True, "data": [], "total": 0, "page": 1, "per_page": 20}
        return {"success": True, "data": [], "total": 0, "raw": raw}


@pytest.mark.parametrize("operation", ["claim", "heartbeat"])
def test_diagnostic_import_does_not_block_claims_or_heartbeats(monkeypatch, operation):
    import builtins

    from app.application.agent_orchestrator import run_diagnostics

    repository, queue = InMemoryAgentRunRepository(), InMemoryTaskExecutionRepository()
    run = repository.save(AgentRun("u", "ordinary queued work"))
    queue.enqueue(run)
    entered, import_release, worker_started, worker_release, renewed = (
        threading.Event() for _ in range(5)
    )
    dispatcher = AgentTaskDispatcher(
        execution_repository=queue,
        run_repository=repository,
        max_workers=1,
        poll_seconds=0.02,
        heartbeat_seconds=0.5,
    )
    monkeypatch.setattr(dispatcher, "_recover_outcomes", lambda: None)
    monkeypatch.setattr(run_diagnostics, "scan_agent_diagnostics", lambda **_: None)

    def execute(*_):
        worker_started.set()
        worker_release.wait(timeout=10)

    monkeypatch.setattr(dispatcher, "_execute_claim", execute)
    original_heartbeat, original_import = queue.heartbeat, builtins.__import__
    imports = []

    def heartbeat(*args, **kwargs):
        result = original_heartbeat(*args, **kwargs)
        if result:
            renewed.set()
        return result

    def blocked_import(name, *args, **kwargs):
        if name == "app.application.agent_orchestrator.run_diagnostics":
            imports.append(name)
            entered.set()
            assert import_release.wait(timeout=10)
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(queue, "heartbeat", heartbeat)
    try:
        if operation == "heartbeat":
            # Establish the original live worker before blocking the next scan.
            dispatcher._last_diagnostic_scan = time.monotonic()
            dispatcher._dispatch_available()
            assert worker_started.wait(timeout=2)
        dispatcher._last_diagnostic_scan = float("-inf")
        monkeypatch.setattr(builtins, "__import__", blocked_import)
        dispatcher.start()
        assert entered.wait(timeout=2)
        if operation == "claim":
            assert worker_started.wait(timeout=2), "diagnostic import blocked the original claim"
            assert queue.get(run.run_id).state == "running"
        else:
            before = queue.get(run.run_id).heartbeat_at
            renewed.clear()
            with dispatcher._active_lock:
                dispatcher._active[run.run_id].next_heartbeat_at -= 10
            assert renewed.wait(timeout=2), "diagnostic import blocked the original heartbeat"
            assert queue.get(run.run_id).heartbeat_at != before
        assert imports == ["app.application.agent_orchestrator.run_diagnostics"]
        assert dispatcher._diagnostic_worker.is_alive()
    finally:
        import_release.set()
        worker_release.set()
        dispatcher.stop(timeout=2)


def test_stopped_diagnostic_import_cannot_start_scan_after_restart(monkeypatch):
    import builtins

    from app.application.agent_orchestrator import run_diagnostics

    entered, release = threading.Event(), threading.Event()
    scans, imports = [], []
    dispatcher = AgentTaskDispatcher(
        execution_repository=InMemoryTaskExecutionRepository(),
        run_repository=InMemoryAgentRunRepository(),
        poll_seconds=0.02,
    )
    monkeypatch.setattr(dispatcher, "_recover_outcomes", lambda: None)
    monkeypatch.setattr(run_diagnostics, "scan_agent_diagnostics", lambda **kw: scans.append(kw))
    original_import = builtins.__import__

    def blocked_import(name, *args, **kwargs):
        if name == "app.application.agent_orchestrator.run_diagnostics":
            imports.append(name)
            entered.set()
            assert release.wait(timeout=10)
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", blocked_import)
    try:
        dispatcher.start()
        assert entered.wait(timeout=2)
        stopped, worker = dispatcher._stop, dispatcher._diagnostic_worker
        assert worker is not None and worker.is_alive()
        dispatcher.stop(timeout=0.05)
        assert stopped.is_set()
        dispatcher.start()
        assert dispatcher._stop is not stopped
        assert dispatcher._diagnostic_worker is worker
        release.set()
        worker.join(timeout=2)
        assert not worker.is_alive()
        assert scans == []
        assert imports == ["app.application.agent_orchestrator.run_diagnostics"]
        assert dispatcher._diagnostic_continue is False
    finally:
        release.set()
        dispatcher.stop(timeout=2)


def _stub_recovery_scans(monkeypatch, first, *, real_feedback=False):
    """Keep the real dispatcher and control only external readback latency."""
    delivered = threading.Event()
    counts = dict.fromkeys(("cancel", "goal", "verification", "outcome", "xiaox", "delivery"), 0)
    scans = (
        ("cancel", "agent_orchestrator.run_lifecycle", "reconcile_cancelled_subtasks"),
        ("goal", "agent_runtime.goal_verification_task", "enqueue_pending_goal_verifications"),
        (
            "verification",
            "agent_orchestrator.verification_recovery",
            "reconcile_pending_verifications",
        ),
        ("outcome", "enterprise_cognition.outcomes", "reconcile_pending_outcomes"),
        ("xiaox", None, "resume_ready_xiaox_runs"),
        ("delivery", "ai_chat.queued_chat_delivery", "reconcile_pending_chat_replies"),
    )
    for name, module, function in scans:

        def observe(*, _name=name, **kwargs):
            counts[_name] += 1
            if _name == "goal":
                first(**kwargs)
            if _name == "delivery":
                delivered.set()
            return 0

        prefix = (
            f"app.application.{module}" if module else "app.infrastructure.xiaox.receipt_projection"
        )
        monkeypatch.setattr(f"{prefix}.{function}", observe)
    if not real_feedback:
        monkeypatch.setattr(AgentTaskDispatcher, "_recover_feedback", lambda *_, **__: None)
    monkeypatch.setattr("app.infrastructure.llm.trace_store.maintain_trace_delivery", lambda: {})
    return delivered, counts


def test_stalled_recovery_does_not_block_other_original_receipts(monkeypatch):
    entered, release = threading.Event(), threading.Event()

    def blocked(**_kwargs):
        entered.set()
        release.wait(timeout=5)

    delivered, counts = _stub_recovery_scans(monkeypatch, blocked)
    dispatcher = AgentTaskDispatcher(
        execution_repository=InMemoryTaskExecutionRepository(),
        run_repository=InMemoryAgentRunRepository(),
    )
    try:
        dispatcher._recover_outcomes()
        assert entered.wait(timeout=2)
        assert delivered.wait(timeout=2), "one stalled observer starved independent recovery"
        assert "cancel_propagation" in dispatcher.snapshot()["recovery_observers"]
        for _ in range(5):
            dispatcher._recover_outcomes()
        assert counts == dict.fromkeys(counts, 1), (
            "a live observer must not be replaced or duplicated"
        )
        before = time.monotonic()
        dispatcher.stop(timeout=0.05)
        assert time.monotonic() - before < 0.5
    finally:
        release.set()
        dispatcher.stop(timeout=2)


def test_recovery_scan_deadline_requests_cooperative_stop_without_cancelling_peers(monkeypatch):
    observed = threading.Event()

    def cancellable(*, stopped, **_):
        assert scenarios._wait_until(stopped, timeout=1), "scan did not receive its deadline cancellation"
        observed.set()

    delivered, counts = _stub_recovery_scans(monkeypatch, cancellable)
    dispatcher = AgentTaskDispatcher(
        execution_repository=InMemoryTaskExecutionRepository(),
        run_repository=InMemoryAgentRunRepository(),
        recovery_timeout_seconds=0.03,
    )
    try:
        dispatcher._recover_outcomes()
        assert delivered.wait(timeout=2) and observed.wait(timeout=2)
        worker = dispatcher._outcome_workers["goal_verification"].thread
        worker.join(timeout=2)
        health = dispatcher.snapshot()["recovery_observers"]
        assert health["goal_verification"]["outcome"] == "timeout"
        assert health["goal_verification"]["running"] is False
        assert dispatcher._stop.is_set() is False
        dispatcher._recover_outcomes()
        assert counts == dict.fromkeys(counts, 1)
    finally:
        dispatcher.stop(timeout=2)


def test_uncancellable_scan_keeps_its_bounded_slot_after_deadline(monkeypatch):
    entered, release = threading.Event(), threading.Event()

    def uncancellable(**_):
        entered.set()
        release.wait(timeout=5)

    delivered, counts = _stub_recovery_scans(monkeypatch, uncancellable)
    dispatcher = AgentTaskDispatcher(
        execution_repository=InMemoryTaskExecutionRepository(),
        run_repository=InMemoryAgentRunRepository(),
        recovery_timeout_seconds=0.03,
    )
    try:
        dispatcher._recover_outcomes()
        assert entered.wait(timeout=2) and delivered.wait(timeout=2)
        assert scenarios._wait_until(
            lambda: dispatcher.snapshot()["recovery_observers"]["goal_verification"][
                "deadline_exceeded"
            ]
        )
        for _ in range(5):
            dispatcher._recover_outcomes()
        assert counts == dict.fromkeys(counts, 1), "timed-out live scans must retain their slot"
        health = dispatcher.snapshot()["recovery_observers"]["goal_verification"]
        assert health["running"] is True
        assert dispatcher._stop.is_set() is False
    finally:
        release.set()
        dispatcher.stop(timeout=2)


def test_recovery_defect_is_isolated_and_does_not_spin(monkeypatch):
    def defect(**_kwargs):
        raise TypeError("private upstream detail")

    delivered, counts = _stub_recovery_scans(monkeypatch, defect)
    dispatcher = AgentTaskDispatcher(
        execution_repository=InMemoryTaskExecutionRepository(),
        run_repository=InMemoryAgentRunRepository(),
    )
    try:
        dispatcher._recover_outcomes()
        assert delivered.wait(timeout=2), "a faulty observer killed other recovery paths"
        for _ in range(5):
            dispatcher._recover_outcomes()
        assert counts == dict.fromkeys(counts, 1)
    finally:
        dispatcher.stop(timeout=2)


def test_recovery_thread_start_failure_does_not_kill_peer_scans(monkeypatch):
    delivered, counts = _stub_recovery_scans(monkeypatch, lambda **_: None)
    original_start = threading.Thread.start

    def start(thread):
        if thread.name.endswith("-recover-goal_verification"):
            raise RuntimeError("thread capacity unavailable")
        return original_start(thread)

    monkeypatch.setattr(threading.Thread, "start", start)
    dispatcher = AgentTaskDispatcher(
        execution_repository=InMemoryTaskExecutionRepository(),
        run_repository=InMemoryAgentRunRepository(),
    )
    try:
        dispatcher._recover_outcomes()
        assert delivered.wait(timeout=2)
        dispatcher._recover_outcomes()
        assert counts["goal"] == 0
        assert all(counts[key] == 1 for key in counts if key != "goal")
        health = dispatcher.snapshot()["recovery_observers"]["goal_verification"]
        assert health["running"] is False and health["error_type"] == "RuntimeError"
    finally:
        dispatcher.stop(timeout=2)


def test_restart_does_not_revive_or_replace_stopped_inflight_observer(monkeypatch):
    entered, release = threading.Event(), threading.Event()
    captured = []

    def blocked(*, stopped, **_):
        captured.append(stopped)
        entered.set()
        release.wait(timeout=5)

    delivered, counts = _stub_recovery_scans(monkeypatch, blocked)
    dispatcher = AgentTaskDispatcher(
        execution_repository=InMemoryTaskExecutionRepository(),
        run_repository=InMemoryAgentRunRepository(),
        poll_seconds=0.02,
    )
    try:
        dispatcher.start()
        assert entered.wait(timeout=2) and delivered.wait(timeout=2)
        dispatcher.stop(timeout=0.1)
        assert captured[0]() is True
        dispatcher.start()
        assert dispatcher.snapshot()["running"] is True
        assert captured[0]() is True, "restart cleared the old scan's stop signal"
        assert counts["goal"] == 1
    finally:
        release.set()
        dispatcher.stop(timeout=2)


@pytest.mark.parametrize("kind", ["verification", "outcome"])
def test_stalled_original_readback_does_not_starve_another_run_of_same_kind(monkeypatch, kind):
    from types import SimpleNamespace

    from app.application.agent_orchestrator import verification_recovery
    from app.application.enterprise_cognition import outcomes

    dispatcher = AgentTaskDispatcher(
        execution_repository=InMemoryTaskExecutionRepository(),
        run_repository=InMemoryAgentRunRepository(),
        max_workers=1,
    )
    entered, completed, release = threading.Event(), threading.Event(), threading.Event()
    calls = []

    def read(run_id, **_):
        calls.append(run_id)
        if run_id == "slow":
            entered.set()
            release.wait(timeout=5)
        else:
            completed.set()
        return {"status": "observed"}

    module = verification_recovery if kind == "verification" else outcomes
    monkeypatch.setattr(
        module,
        "_candidates",
        lambda *_: [SimpleNamespace(run_id="slow"), SimpleNamespace(run_id="fast")],
    )
    monkeypatch.setattr(
        module,
        "recover_stopped_verification" if kind == "verification" else "recover_terminal_outcome",
        read,
    )
    scan = (
        module.reconcile_pending_verifications
        if kind == "verification"
        else module.reconcile_pending_outcomes
    )
    try:
        assert (
            scan(
                repository=dispatcher._run_repo,
                submit=lambda run_id, operation: dispatcher._submit_recovery_read(
                    kind, run_id, operation, dispatcher._stop
                ),
            )
            == 2
        )
        assert entered.wait(timeout=2) and completed.wait(timeout=2)
        for _ in range(5):
            assert (
                dispatcher._submit_recovery_read(
                    kind, "slow", lambda: pytest.fail("duplicate readback"), dispatcher._stop
                )
                is False
            )
        assert calls.count("slow") == calls.count("fast") == 1
        dispatcher.stop(timeout=0.05)
        assert (
            dispatcher._submit_recovery_read(kind, "after-stop", lambda: None, dispatcher._stop)
            is False
        )
    finally:
        release.set()
        dispatcher.stop(timeout=2)


def test_stalled_readbacks_keep_a_bounded_number_of_slots():
    dispatcher = AgentTaskDispatcher(
        execution_repository=InMemoryTaskExecutionRepository(),
        run_repository=InMemoryAgentRunRepository(),
        max_workers=2,
    )
    release = threading.Event()
    try:
        for index in range(2):
            assert dispatcher._submit_recovery_read(
                "verification", str(index), lambda: release.wait(timeout=5), dispatcher._stop
            )
        for index in range(2, 20):
            assert not dispatcher._submit_recovery_read(
                "verification", str(index), lambda: pytest.fail("capacity leak"), dispatcher._stop
            )
        assert dispatcher.snapshot()["recovery_readbacks"] == 2
    finally:
        release.set()
        dispatcher.stop(timeout=2)


def test_dispatcher_runs_two_tasks_concurrently_with_stable_idempotency_keys(actor) -> None:
    run_repository = InMemoryAgentRunRepository()
    queue = InMemoryTaskExecutionRepository()
    executor = _ConcurrentExecutor()
    runs = [_queued_run(actor, "task-one"), _queued_run(actor, "task-two")]
    for run in runs:
        run_repository.save(run)
        queue.enqueue(run, requested_by=str(actor.user_id))
    dispatcher = AgentTaskDispatcher(
        execution_repository=queue,
        run_repository=run_repository,
        max_workers=2,
        poll_seconds=0.02,
        orchestrator_factory=lambda repository: scenarios._orchestrator_factory(repository, executor),
    )

    dispatcher.start()
    try:
        # Cold workflow imports can outlast a short polling window in a fresh process.
        assert executor.two_started.wait(timeout=30), scenarios._startup_failure_details(run_repository, runs)
        assert dispatcher.snapshot()["active_count"] == 2
        executor.release.set()
        assert scenarios._wait_until(
            lambda: all(
                (receipt := queue.get(run.run_id)) is not None and receipt.state == "succeeded"
                for run in runs
            ),
            timeout=30,
        )
        assert all(run_repository.get(run.run_id).status == "completed" for run in runs)
    finally:
        executor.release.set()
        dispatcher.stop()

    assert executor.max_active == 2
    assert sorted(str(context["task_id"]) for context in executor.contexts) == [
        "task-one",
        "task-two",
    ]
    keys = {str(context["idempotency_key"]) for context in executor.contexts}
    assert len(keys) == 2 and all(key.startswith("agent:run_") for key in keys)


def test_expired_idempotent_step_recovers_but_non_idempotent_step_fails_closed(actor) -> None:
    repository = InMemoryAgentRunRepository()
    executor = _ConcurrentExecutor()
    executor.release.set()

    idempotent = _queued_run(actor, "recoverable")
    idempotent.status = "running"
    idempotent.steps[0].status = "running"
    idempotent.tool_calls.append(
        ToolCall(
            step_id=idempotent.steps[0].step_id,
            node_id="query",
            tool_id="business_db",
            action="read",
            status="running",
        )
    )
    repository.save(idempotent)
    recovered = scenarios._orchestrator_factory(repository, executor).execute_dispatched_run(
        idempotent.run_id,
        recovered=True,
    )

    assert recovered is not None
    assert recovered.status == "completed", recovered.to_dict()
    assert len(recovered.tool_calls) == 2
    assert recovered.tool_calls[0].status == "failed"
    assert recovered.tool_calls[0].error == "worker_lease_expired"
    assert recovered.tool_calls[1].metadata["idempotency_key"].endswith(recovered.steps[0].step_id)

    unsafe = _queued_run(actor, "unsafe", idempotent=False)
    unsafe.status = "running"
    unsafe.steps[0].status = "running"
    repository.save(unsafe)
    calls_before = len(executor.contexts)
    blocked = scenarios._orchestrator_factory(repository, executor).execute_dispatched_run(
        unsafe.run_id,
        recovered=True,
    )

    assert blocked is not None
    assert blocked.status == "blocked"
    assert blocked.error == "non_idempotent_recovery_blocked"
    assert blocked.metadata["non_retryable"] is True
    assert blocked.metadata["recovery"]["state"] == "manual_reconciliation_required"
    assert len(executor.contexts) == calls_before


@pytest.mark.parametrize("legacy_claim", [False, True])
def test_quote_recovery_uses_real_registry_and_does_not_replay_unknown_write(legacy_claim, actor):
    from app.application.workflow.workflow_types import WorkflowNode

    repository = InMemoryAgentRunRepository()
    executor = _ConcurrentExecutor()
    executor.release.set()
    orchestrator = scenarios._orchestrator_factory(repository, executor)
    run = _queued_run(actor, "unknown-quote")
    run.steps = [
        orchestrator._step_from_node(
            WorkflowNode(
                node_id="quote",
                tool_id="sales",
                action="quote",
                idempotent=True,
                params={
                    "customer_id": 1,
                    "items": [{"product_id": 2, "quantity": 1, "unit_price": 50}],
                },
            )
        )
    ]
    assert run.steps[0].idempotent is False  # Registry overrides planner optimism.
    if legacy_claim:
        run.steps[0].idempotent = True  # Simulate an already persisted pre-fix plan.
    run.status = "running"
    run.steps[0].status = "running"
    repository.save(run)
    recovered = orchestrator.execute_dispatched_run(run.run_id, recovered=True)
    assert recovered.status == "blocked"
    assert recovered.error == "non_idempotent_recovery_blocked"
    assert executor.contexts == []


def test_dispatcher_restart_claims_expired_lease_and_completes_idempotent_task(actor) -> None:
    repository = InMemoryAgentRunRepository()
    queue = InMemoryTaskExecutionRepository()
    executor = _ConcurrentExecutor()
    executor.release.set()
    run = _queued_run(actor, "restart-recovery")
    run.status = "running"
    run.steps[0].status = "running"
    run.tool_calls.append(
        ToolCall(
            step_id=run.steps[0].step_id,
            node_id="query",
            tool_id="business_db",
            action="read",
            status="running",
        )
    )
    repository.save(run)
    queue.enqueue(run, requested_by=str(actor.user_id))
    assert queue.claim("stopped-process", lease_seconds=0.01) is not None
    time.sleep(1.05)
    dispatcher = AgentTaskDispatcher(
        execution_repository=queue,
        run_repository=repository,
        max_workers=1,
        poll_seconds=0.02,
        orchestrator_factory=lambda run_repository: scenarios._orchestrator_factory(
            run_repository,
            executor,
        ),
    )

    dispatcher.start()
    try:
        assert scenarios._wait_until(
            lambda: (receipt := queue.get(run.run_id)) is not None and receipt.state == "succeeded",
            timeout=30,
        )
    finally:
        dispatcher.stop()

    execution = queue.get(run.run_id)
    recovered = repository.get(run.run_id)
    assert execution is not None and execution.recovery_count == 1
    assert execution.state == "succeeded"
    assert recovered is not None and recovered.status == "completed"
    assert len(recovered.tool_calls) == 2 and len(executor.contexts) == 1
    assert recovered.tool_calls[0].error == "worker_lease_expired"


def test_timeout_unknown_releases_worker_slot_and_prevents_repair_replay(monkeypatch, actor):
    monkeypatch.setenv("XCAGI_AGENT_TOOL_HARD_TIMEOUT_REQUIRED", "true")
    repository = InMemoryAgentRunRepository()
    queue = InMemoryTaskExecutionRepository()
    calls = []

    class DeadlineExecutor:
        def execute_with_deadline(self, step, *, runtime_context, deadline_monotonic):
            assert deadline_monotonic == runtime_context["deadline_monotonic"]
            calls.append(runtime_context["idempotency_key"])
            raise TimeoutError

    runs = [_queued_run(actor, "timeout-one"), _queued_run(actor, "timeout-two")]
    for run in runs:
        run.metadata["repair_overrides"] = {"query": {"retry": True, "max_attempts": 3}}
        repository.save(run)
        queue.enqueue(run)
    dispatcher = AgentTaskDispatcher(
        execution_repository=queue,
        run_repository=repository,
        max_workers=1,
        poll_seconds=0.02,
        orchestrator_factory=lambda repo: scenarios._orchestrator_factory(repo, DeadlineExecutor()),
    )
    dispatcher.start()
    try:
        assert scenarios._wait_until(
            lambda: all(
                queue.get(run.run_id).state == "unknown"
                and queue.get(run.run_id).last_error_code == "needs_verification"
                for run in runs
            )
        )
        assert scenarios._wait_until(lambda: dispatcher.snapshot()["active_count"] == 0)
        assert len(calls) == 2 and len(set(calls)) == 2
        for run in runs:
            stored = repository.get(run.run_id)
            assert stored.status == "blocked"
            assert stored.metadata["non_retryable"] is True
            assert stored.metadata["recovery"]["state"] == "manual_reconciliation_required"
            assert stored.steps[0].attempt_count == 1
            with pytest.raises(ValueError):
                scenarios._orchestrator_factory(repository, DeadlineExecutor()).retry_run(run.run_id)
    finally:
        dispatcher.stop()


@pytest.mark.parametrize("open_effect", [False, True])
def test_worker_assertion_persists_matching_run_task_and_queue(monkeypatch, actor, open_effect):
    repository = InMemoryAgentRunRepository()
    queue = InMemoryTaskExecutionRepository()
    run = _queued_run(actor, "worker-assertion")
    repository.save(run)
    queue.enqueue(run)
    claim = queue.claim("worker", lease_seconds=30)

    def fail_before_tool(*_args, **_kwargs):
        if open_effect:
            assert queue.mark_open_effect(
                run.run_id, "external", owner_id="worker", execution_count=claim.execution_count
            )
        raise AssertionError("workflow initialization failed")

    monkeypatch.setattr(AgentOrchestrator, "_execute_ready_steps", fail_before_tool)
    AgentTaskDispatcher(execution_repository=queue, run_repository=repository)._execute_claim(
        claim, "worker"
    )
    saved = repository.get(run.run_id)
    task = repository.get_task(user_id=run.user_id, task_id="worker-assertion")
    execution = queue.get(run.run_id)
    assert saved.status == task.status == ("blocked" if open_effect else "failed")
    assert execution.state == ("unknown" if open_effect else "failed")
    assert execution.last_error_code == (
        "needs_verification" if open_effect else "worker_execution_failed"
    )
    assert bool(saved.metadata.get("non_retryable")) is open_effect
    assert not saved.tool_calls
    assert queue.claim("another-worker", lease_seconds=30) is None


@pytest.mark.parametrize(
    "status, tool, output, expected",
    [
        ("paused", "products", {}, "paused"),
        ("blocked", "products", {}, "blocked"),
        ("waiting_user", "clarify", {}, "waiting_input"),
        ("waiting_user", "products", {}, "waiting_approval"),
        ("completed", "products", {"success": True, "pending_approval": True}, "waiting_approval"),
        ("completed", "products", {"success": True, "requires_token": True}, "waiting_auth"),
        ("completed", "products", {"success": True, "outcome_unknown": True}, "unknown"),
        ("running", "products", {}, "unknown"),
    ],
)
def test_worker_yield_preserves_unfinished_receipts(actor, status, tool, output, expected):
    scenarios.check_worker_yield_preserves_unfinished_receipts(_queued_run, actor, status, tool, output, expected)


@pytest.mark.parametrize(
    "state",
    ["waiting_approval", "waiting_auth", "waiting_input", "unknown", "timeout", "timed_out"],
)
def test_real_step_preserves_accepted_wait_without_inventing_unknown(actor, state):
    scenarios.check_real_step_preserves_accepted_wait_without_inventing_unknown(_queued_run, actor, state)


@pytest.mark.parametrize(
    ("receipt", "expected"),
    [
        ({"execution_state": "paused"}, ("paused", "")),
        ({"execution_state": "blocked"}, ("blocked", "")),
        (
            {"execution_state": "blocked", "error_code": "runtime_policy_blocked"},
            ("blocked", "runtime_policy_blocked"),
        ),
        (
            {"execution_state": "blocked", "error_code": "owner_changed"},
            ("blocked", "owner_changed"),
        ),
        ({"execution_state": "waiting_user", "needs_user_input": True}, ("waiting_input", "")),
        ({"execution_state": "waiting_user", "requires_token": True}, ("waiting_auth", "")),
        ({"execution_state": "waiting_user", "pending_approval": True}, ("waiting_approval", "")),
        ({"execution_state": "waiting_input"}, ("waiting_input", "")),
        ({"execution_state": "waiting_auth"}, ("waiting_auth", "")),
        ({"execution_state": "waiting_approval"}, ("waiting_approval", "")),
        ({"execution_state": "running"}, ("waiting_approval", "")),
        ({"execution_state": "cancelled"}, ("cancelled", "")),
        ({"execution_state": "rejected"}, ("rejected", "")),
        ({"execution_state": "unknown"}, ("unknown", "needs_verification")),
        ({"execution_state": "partial"}, ("unknown", "needs_verification")),
        (
            {"execution_state": "blocked", "reconciliation_required": True},
            ("unknown", "needs_verification"),
        ),
        ({"execution_state": "completed", "ok": False}, ("unknown", "needs_verification")),
        (
            {"execution_state": "completed", "ok": True, "reconciliation_required": True},
            ("unknown", "needs_verification"),
        ),
        ({"execution_state": "completed", "ok": True}, ("succeeded", "")),
        ({"execution_state": "failed", "error_code": "model_error"}, ("failed", "model_error")),
        ({"execution_state": "unexpected"}, ("unknown", "needs_verification")),
    ],
)
def test_xiaox_queue_outcome_preserves_receipt_state(receipt, expected):
    scenarios.check_xiaox_queue_outcome_preserves_receipt_state(receipt, expected)


def test_restart_retains_measured_child_time_and_reserves_unconfirmed_lease_tail(
    trusted_actor, monkeypatch, tmp_path, admission_sessions, request
):
    scenarios.check_restart_retains_measured_child_time_and_reserves_unconfirmed_lease_tail(trusted_actor, monkeypatch, tmp_path, admission_sessions, request)


def test_unrelated_live_worker_cannot_supply_child_time_authority(
    trusted_actor, monkeypatch, tmp_path, admission_sessions, request
):
    scenarios.check_unrelated_live_worker_cannot_supply_child_time_authority(_queued_run, trusted_actor, monkeypatch, tmp_path, admission_sessions, request)


def test_parent_time_fold_retries_a_child_finish_between_snapshot_and_queue_read(
    trusted_actor, monkeypatch, tmp_path, admission_sessions, request
):
    scenarios.check_parent_time_fold_retries_a_child_finish_between_snapshot_and_queue_read(trusted_actor, monkeypatch, tmp_path, admission_sessions, request)


@pytest.mark.parametrize("old_evidence", ["started_attempt", "completed_call"])
def test_used_legacy_child_without_intervals_cannot_refill_or_double_charge_parent(
    trusted_actor, monkeypatch, tmp_path, old_evidence, admission_sessions, request
):
    import copy
    import json

    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_orchestrator.task_execution_sql_repository import (
        SQLAlchemyTaskExecutionRepository,
    )
    from app.application.agent_runtime.verification_budget import (
        record_runtime_time,
        runtime_time_remaining,
    )
    from app.db.models.agent import AgentRunRecord
    from app.infrastructure.xiaox.binding import XiaoxBindingError, XiaoxBindingStore
    from tests.test_application.test_xiaox_plan_revisions import (
        _controlled_runtime_clock,
        _time_budget_bridge,
    )

    clock = _controlled_runtime_clock(monkeypatch)
    setup = _time_budget_bridge(
        trusted_actor,
        monkeypatch,
        tmp_path,
        ledger_factory=admission_sessions,
        runtime_config={},
    )
    scenarios._assert_time_ledger_dialect(setup, request)
    # The old scalar can include the synchronous child's time already. Missing
    # interval provenance cannot establish which part of this seven seconds did.
    # Freeze the pre-interval representation before any timed child is admitted;
    # an already-initialized ledger must never be erased to recreate an old run.
    setup.store.update(
        setup.run.run_id,
        lambda _run, metadata: metadata.update(
            runtime_config={"max_active_seconds": 40.0}, active_seconds=7.0
        ),
    )
    child = scenarios._admit_deferred_timed_child(setup, monkeypatch)
    if old_evidence == "started_attempt":
        queue = SQLAlchemyTaskExecutionRepository(session_factory=admission_sessions)
        scenarios._start_original_timed_attempt(
            setup.store.repository, queue, child, owner="pre-upgrade-worker"
        )
    else:
        from app.application import get_customer_app_service

        monkeypatch.setattr(
            "app.application.customer_app_service.get_customers_session", setup.actor.factory
        )

        def dispatch(tool, action, params):
            clock[0] += 5.0
            raw = get_customer_app_service().get_all(keyword=params["keyword"], page=1, per_page=20)
            return {
                "success": bool(raw.get("success")),
                "data": raw.get("data", []),
                "total": raw.get("total"),
                "raw": raw,
            }

        monkeypatch.setattr(
            "app.application.facades.tools_facade.execute_registered_workflow_tool", dispatch
        )
        completed = setup.bridge.orchestrator.execute_dispatched_run(child.run_id)
        assert completed.status == "completed", completed.to_dict()
        assert completed.tool_calls[0].status == "completed"
        assert completed.tool_calls[0].metadata["verification"]["status"] in {
            "verified",
            "not_required",
        }
    before = setup.store.repository.get(child.run_id)
    calls = [call.to_dict() for call in before.tool_calls]
    assert before.metadata["execution"]["active_time"]["segments"]
    assert setup.store.get(setup.run.run_id).metadata["active_seconds"] == 7.0

    # Represent the historical SQL shape at the upgrade boundary, retaining
    # actual execution and QC evidence. Ordinary save is separately forbidden
    # from removing this host-owned field on a newly measured task.
    with setup.store.repository.transaction() as db:
        row = db.get(AgentRunRecord, child.run_id)
        payload = json.loads(row.payload_json)
        payload["metadata"]["execution"].pop("active_time")
        row.payload_json = json.dumps(payload, ensure_ascii=False)
    reopened = SQLAlchemyAgentRunRepository(session_factory=admission_sessions, auto_create=False)
    store = XiaoxBindingStore(reopened)
    settled = store.reconcile_active_time(setup.run.run_id)
    accounting = settled.metadata["active_budget"]
    assert settled.metadata["active_seconds"] == accounting["initial_seconds"] == 7.0
    assert accounting["measured"] == []
    assert accounting["legacy_unresolved"] == {
        child.run_id: {
            "reason": "missing_execution_intervals",
            "parent_call_id": "deferred-read",
        }
    }
    assert accounting["legacy_reserved_seconds"] == 23.0
    assert settled.metadata["active_reserved_seconds"] == 23.0
    assert runtime_time_remaining(settled.run, settled.metadata) == 0.0
    assert runtime_time_remaining(settled.run, settled.metadata, verification=True) == 10.0
    with pytest.raises(XiaoxBindingError) as error:
        store.check_current(setup.run.run_id)
    assert error.value.code == "time_reconciliation_required"
    assert [call.to_dict() for call in reopened.get(child.run_id).tool_calls] == calls

    changed = copy.deepcopy(settled.run)
    changed.metadata["xiaox_runtime"]["active_budget"]["legacy_unresolved"] = {}
    changed.metadata["xiaox_runtime"]["active_budget"]["legacy_reserved_seconds"] = 0.0
    with pytest.raises(ValueError):
        reopened.save(changed)
    clock[0] += 20.0
    started = clock[0]
    clock[0] += 4.0
    store.update(
        setup.run.run_id, lambda _run, metadata: record_runtime_time(metadata, started, clock[0])
    )
    again = store.reconcile_active_time(setup.run.run_id)
    assert again.metadata["active_seconds"] == 11.0
    assert again.metadata["active_budget"]["initial_seconds"] == 7.0
    assert again.metadata["active_budget"]["legacy_reserved_seconds"] == 23.0
    assert runtime_time_remaining(again.run, again.metadata, verification=True) == 6.0
    assert [call.to_dict() for call in reopened.get(child.run_id).tool_calls] == calls


@pytest.mark.parametrize("concurrent_action", ["start", "stop"])
def test_dispatcher_serializes_coordinator_startup(monkeypatch, concurrent_action):
    dispatcher = AgentTaskDispatcher(
        run_repository=InMemoryAgentRunRepository(),
        execution_repository=InMemoryTaskExecutionRepository(),
    )
    entered, release, attempting = (threading.Event() for _ in range(3))
    launches = []
    original_start = threading.Thread.start

    def delayed_start(thread):
        if thread.name == f"{dispatcher.instance_id}-coordinator":
            launches.append(thread)
            if len(launches) == 1:
                entered.set()
                assert release.wait(5)
        original_start(thread)

    def invoke_concurrently():
        attempting.set()
        getattr(dispatcher, concurrent_action)()

    monkeypatch.setattr(threading.Thread, "start", delayed_start)
    monkeypatch.setattr(dispatcher, "_dispatch_available", lambda: None)
    try:
        with ThreadPoolExecutor(max_workers=2) as callers:
            first = callers.submit(dispatcher.start)
            assert entered.wait(3)
            second = callers.submit(invoke_concurrently)
            try:
                assert attempting.wait(3)
                with pytest.raises(TimeoutError):
                    second.result(timeout=0.1)
            finally:
                release.set()
            first.result(timeout=3)
            second.result(timeout=3)
        assert len(launches) == 1
        assert dispatcher.snapshot()["running"] is (concurrent_action == "start")
    finally:
        release.set()
        dispatcher.stop()
    assert all(not thread.is_alive() for thread in launches)


def test_dispatcher_retries_start_after_thread_creation_fails(monkeypatch):
    dispatcher = AgentTaskDispatcher(
        run_repository=InMemoryAgentRunRepository(),
        execution_repository=InMemoryTaskExecutionRepository(),
    )

    def fail_start(thread):
        raise RuntimeError("thread capacity exhausted")

    with monkeypatch.context() as patch:
        patch.setattr(threading.Thread, "start", fail_start)
        with pytest.raises(RuntimeError, match="thread capacity exhausted"):
            dispatcher.start()
    dispatcher.stop()
    monkeypatch.setattr(dispatcher, "_dispatch_available", lambda: None)
    try:
        dispatcher.start()
        assert dispatcher.snapshot()["running"]
    finally:
        dispatcher.stop()


def test_worker_start_failure_leaves_fenced_claim_recoverable_and_peers_available(monkeypatch):
    repository, queue = InMemoryAgentRunRepository(), InMemoryTaskExecutionRepository()
    first = repository.save(AgentRun("u", "first"))
    second = repository.save(AgentRun("u", "second"))
    queue.enqueue(first, priority=1)
    queue.enqueue(second, priority=2)
    dispatcher = AgentTaskDispatcher(
        execution_repository=queue, run_repository=repository, max_workers=1
    )
    monkeypatch.setattr(dispatcher, "_recover_outcomes", lambda: None)
    monkeypatch.setattr(dispatcher, "_diagnose_runs", lambda: None)
    entered, release = threading.Event(), threading.Event()
    executed = []
    original_start = threading.Thread.start

    def execute(execution, _owner):
        executed.append(execution.run_id)
        entered.set()
        release.wait(3)

    def fail_first(thread):
        if thread.name == f"agent-task-{first.run_id[-10:]}":
            raise RuntimeError("thread capacity exhausted")
        original_start(thread)

    monkeypatch.setattr(dispatcher, "_execute_claim", execute)
    monkeypatch.setattr(threading.Thread, "start", fail_first)
    try:
        dispatcher._dispatch_available()
        original = queue.get(first.run_id)
        assert original.state == "running"
        assert dispatcher.snapshot()["active_count"] == 0
        assert not queue.lifecycle(first.run_id).get("effects")
        assert not executed
        dispatcher._dispatch_available()
        assert entered.wait(2)
        assert executed == [second.run_id]
        recovered = queue.claim(
            "replacement",
            lease_seconds=15,
            run_id=first.run_id,
            now=original.lease_expires_at,
        )
        assert recovered is not None
        assert recovered.execution_count == original.execution_count + 1
        assert recovered.recovery_count == 1
        assert recovered.run_id == first.run_id
    finally:
        release.set()
        dispatcher.stop(timeout=2)


@pytest.mark.parametrize("cancel_restart", [False, True])
def test_restart_during_drain_preserves_old_stop_and_latest_intent(monkeypatch, cancel_restart):
    repository, queue = InMemoryAgentRunRepository(), InMemoryTaskExecutionRepository()
    dispatcher = AgentTaskDispatcher(
        execution_repository=queue, run_repository=repository, max_workers=1, poll_seconds=0.02
    )
    first = repository.save(AgentRun("u", "first"))
    second = repository.save(AgentRun("u", "second"))
    queue.enqueue(first)
    entered, release, resumed = (threading.Event() for _ in range(3))
    calls = []

    def execute(claim, owner):
        calls.append(claim.run_id)
        if claim.run_id == first.run_id:
            entered.set()
            assert release.wait(5)
        queue.finish(claim.run_id, owner, "completed", execution_count=claim.execution_count)
        if claim.run_id == second.run_id:
            resumed.set()

    monkeypatch.setattr(dispatcher, "_recover_outcomes", lambda: None)
    monkeypatch.setattr(dispatcher, "_diagnose_runs", lambda: None)
    monkeypatch.setattr(dispatcher, "_execute_claim", execute)
    try:
        dispatcher.start()
        assert entered.wait(2)
        generation = dispatcher._stop
        coordinator = dispatcher._coordinator
        dispatcher.stop(timeout=0.01)
        queue.enqueue(second)
        dispatcher.start()
        dispatcher.start()
        assert dispatcher._coordinator is coordinator
        assert generation.is_set() and dispatcher.snapshot()["draining"]
        if cancel_restart:
            dispatcher.stop(timeout=0.01)
        release.set()
        if cancel_restart:
            coordinator.join(2)
            assert not coordinator.is_alive()
            assert queue.get(second.run_id).state == "queued"
            assert calls == [first.run_id]
        else:
            assert resumed.wait(2)
            assert generation.is_set() and dispatcher.snapshot()["running"]
            assert calls == [first.run_id, second.run_id]
    finally:
        release.set()
        dispatcher.stop(timeout=2)


def test_stop_drains_original_worker_lease_without_claiming_new_work(monkeypatch):
    repository, queue = InMemoryAgentRunRepository(), InMemoryTaskExecutionRepository()
    run = repository.save(AgentRun("u", "original"))
    queue.enqueue(run)
    entered, release, renewed = (threading.Event() for _ in range(3))
    dispatcher = AgentTaskDispatcher(
        execution_repository=queue,
        run_repository=repository,
        max_workers=1,
        poll_seconds=0.02,
        lease_seconds=3,
        heartbeat_seconds=0.5,
    )
    monkeypatch.setattr(dispatcher, "_recover_outcomes", lambda: None)
    monkeypatch.setattr(dispatcher, "_diagnose_runs", lambda: None)

    def execute(*_):
        entered.set()
        release.wait(10)

    monkeypatch.setattr(dispatcher, "_execute_claim", execute)
    original_heartbeat = queue.heartbeat

    def heartbeat(*args, **kwargs):
        result = original_heartbeat(*args, **kwargs)
        if result and dispatcher._stop.is_set():
            renewed.set()
        return result

    monkeypatch.setattr(queue, "heartbeat", heartbeat)
    try:
        dispatcher.start()
        assert entered.wait(2)
        other = repository.save(AgentRun("u", "next"))
        queue.enqueue(other)
        dispatcher.stop(timeout=0.01)
        assert dispatcher.snapshot()["draining"] is True
        assert dispatcher.snapshot()["running"] is False
        assert renewed.wait(2)
        assert queue.get(other.run_id).state == "queued"
    finally:
        release.set()
        dispatcher.stop(timeout=2)
    assert dispatcher.snapshot()["active_count"] == 0
    assert dispatcher.snapshot()["draining"] is False


@pytest.mark.parametrize("replace_expired", [False, True], ids=["recover", "reclaimed"])
def test_worker_heartbeat_fault_isolated_to_original_claim(
    admission_sessions, monkeypatch, replace_expired
):
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace

    from sqlalchemy.exc import TimeoutError as SQLAlchemyTimeoutError

    from app.application.agent_orchestrator import SQLAlchemyAgentRunRepository, task_dispatcher
    from app.application.agent_orchestrator import task_execution_sql_repository as sql_queue

    runs = SQLAlchemyAgentRunRepository(session_factory=admission_sessions)
    queue = sql_queue.SQLAlchemyTaskExecutionRepository(session_factory=admission_sessions)
    dispatcher = AgentTaskDispatcher(
        run_repository=runs,
        execution_repository=queue,
        max_workers=2,
        lease_seconds=4,
        heartbeat_seconds=2,
    )
    origin = datetime.now(UTC)
    elapsed = 0.0

    def timestamp():
        return (origin + timedelta(seconds=elapsed)).isoformat()

    monkeypatch.setattr(sql_queue, "utc_now_iso", timestamp)
    monkeypatch.setattr(task_dispatcher, "time", SimpleNamespace(monotonic=lambda: elapsed))
    failed = runs.save(AgentRun("worker-test", "first"))
    healthy = runs.save(AgentRun("worker-test", "second"))
    queue.enqueue(failed, priority=1)
    queue.enqueue(healthy, priority=2)
    release = threading.Event()
    monkeypatch.setattr(dispatcher, "_execute_claim", lambda *_: release.wait(30))
    monkeypatch.setattr(dispatcher, "_recover_outcomes", lambda: None)
    monkeypatch.setattr(dispatcher, "_diagnose_runs", lambda: None)
    renew = queue.heartbeat
    attempts = []

    def heartbeat(run_id, owner_id, **kwargs):
        nonlocal elapsed
        attempts.append(run_id)
        if run_id == failed.run_id and attempts.count(run_id) == 1:
            if replace_expired:
                raise SQLAlchemyTimeoutError("injected pool timeout")
            raise OSError("injected connection loss")
        result = renew(run_id, owner_id, **kwargs)
        if run_id == failed.run_id and not replace_expired and attempts.count(run_id) == 2:
            # The SQL deadline is anchored before I/O. Delay delivery of its ACK.
            elapsed += 2.5
        return result

    monkeypatch.setattr(queue, "heartbeat", heartbeat)
    try:
        dispatcher._dispatch_available()
        first = queue.get(failed.run_id)
        second = queue.get(healthy.run_id)
        assert first.execution_count == second.execution_count == 1
        elapsed = 2.0
        dispatcher._prune_and_heartbeat()
        assert attempts == [failed.run_id, healthy.run_id]
        assert queue.get(failed.run_id).lease_expires_at == first.lease_expires_at
        assert queue.get(healthy.run_id).lease_expires_at > second.lease_expires_at
        dispatcher._prune_and_heartbeat()
        assert attempts == [failed.run_id, healthy.run_id]

        if replace_expired:
            elapsed = 4.5
            replacement = queue.claim("replacement", run_id=failed.run_id, lease_seconds=4)
            assert replacement.execution_count == first.execution_count + 1
            elapsed = 5.0
            dispatcher._prune_and_heartbeat()
            current = queue.get(failed.run_id)
            assert current.lease_owner == "replacement"
            assert current.execution_count == replacement.execution_count
            assert current.heartbeat_at == replacement.heartbeat_at
            assert current.lease_expires_at == replacement.lease_expires_at
            assert attempts == [failed.run_id, healthy.run_id, failed.run_id, healthy.run_id]
        else:
            elapsed = 3.0
            dispatcher._prune_and_heartbeat()
            current = queue.get(failed.run_id)
            assert attempts == [failed.run_id, healthy.run_id, failed.run_id]
            assert current.lease_expires_at > first.lease_expires_at
            assert (current.lease_owner, current.execution_count) == (
                first.lease_owner,
                first.execution_count,
            )
            # A slow ACK must leave the next attempt due before the SQL lease expires.
            dispatcher._prune_and_heartbeat()
            assert queue.get(failed.run_id).lease_expires_at > current.lease_expires_at
    finally:
        release.set()
        dispatcher.stop(timeout=5)


@pytest.mark.parametrize("fault_site", ["claim", "storage_check"])
def test_dispatcher_retries_pool_timeout_without_duplicate_claim(
    admission_sessions, monkeypatch, fault_site
):
    from sqlalchemy.exc import TimeoutError as SQLAlchemyTimeoutError

    from app.application.agent_orchestrator import SQLAlchemyAgentRunRepository, task_dispatcher
    from app.application.agent_orchestrator.task_execution_sql_repository import (
        SQLAlchemyTaskExecutionRepository,
    )

    runs = SQLAlchemyAgentRunRepository(session_factory=admission_sessions)
    queue = SQLAlchemyTaskExecutionRepository(session_factory=admission_sessions)
    run = runs.save(AgentRun("worker-test", "pool timeout during admission"))
    queue.enqueue(run)
    dispatcher = AgentTaskDispatcher(
        run_repository=runs, execution_repository=queue, max_workers=1, poll_seconds=0.02
    )
    monkeypatch.setattr(dispatcher, "_recover_outcomes", lambda: None)
    monkeypatch.setattr(dispatcher, "_diagnose_runs", lambda: None)
    target, name = (
        (queue, "claim")
        if fault_site == "claim"
        else (task_dispatcher, "assert_shared_task_storage")
    )
    operation = getattr(target, name)
    faulted, received, release = (threading.Event() for _ in range(3))
    deliveries = []

    def fail_once(*args, **kwargs):
        if not faulted.is_set():
            faulted.set()
            raise SQLAlchemyTimeoutError("injected checkout timeout")
        return operation(*args, **kwargs)

    def hold_claim(execution, owner):
        deliveries.append((execution.run_id, execution.execution_count, owner))
        received.set()
        release.wait(30)

    monkeypatch.setattr(target, name, fail_once)
    monkeypatch.setattr(dispatcher, "_execute_claim", hold_claim)
    try:
        dispatcher.start()
        assert faulted.wait(5)
        assert received.wait(10), "original coordinator did not recover"
        stored = queue.get(run.run_id)
        assert dispatcher.snapshot()["running"]
        assert stored is not None
        assert stored.execution_count == 1 and stored.recovery_count == 0
        assert deliveries == [(run.run_id, 1, stored.lease_owner)]
    finally:
        release.set()
        dispatcher.stop(timeout=5)


def test_fast_backlog_yields_to_coordinator_between_bounded_admission_sweeps(monkeypatch):
    repository, queue = InMemoryAgentRunRepository(), InMemoryTaskExecutionRepository()
    runs = [repository.save(AgentRun("u", f"fast-{index}")) for index in range(5)]
    for index, run in enumerate(runs):
        queue.enqueue(run, priority=index)
    dispatcher = AgentTaskDispatcher(
        run_repository=repository, execution_repository=queue, max_workers=2
    )
    monkeypatch.setattr(dispatcher, "_recover_outcomes", lambda: None)
    monkeypatch.setattr(dispatcher, "_diagnose_runs", lambda: None)
    delivered = []

    def immediate_execute(execution, owner):
        delivered.append(execution.run_id)
        assert queue.finish(
            execution.run_id, owner, "succeeded", execution_count=execution.execution_count
        ) is not None
        with dispatcher._active_lock:
            dispatcher._active.pop(execution.run_id)
        dispatcher.notify()

    monkeypatch.setattr(dispatcher, "_execute_claim", immediate_execute)
    # Deterministically model a task finishing before the next claim, without
    # sleeping or depending on OS thread scheduling.
    original_start = threading.Thread.start

    def inline_start(thread):
        if thread.name.startswith("agent-task-"):
            thread.run()
        else:
            original_start(thread)

    monkeypatch.setattr(threading.Thread, "start", inline_start)
    dispatcher._dispatch_available()
    assert delivered == [run.run_id for run in runs[:2]]
    assert dispatcher._wake.is_set()
    assert dispatcher.snapshot()["active_count"] == 0
    dispatcher._dispatch_available()
    assert delivered == [run.run_id for run in runs[:4]]
    dispatcher._dispatch_available()
    assert delivered == [run.run_id for run in runs]
    assert all(queue.get(run.run_id).execution_count == 1 for run in runs)


@pytest.mark.parametrize("fault", ["before_commit", "lost_ack", "persistent", "cancel"])
def test_worker_settlement_retries_only_same_sql_claim(plan_admission, monkeypatch, fault):
    from types import SimpleNamespace

    submit, repository, queue = plan_admission
    run = submit("settlement")
    claim = queue.claim("worker", lease_seconds=60)
    calls, writes, observed = [], [], []
    finish = queue.finish

    def execute(run_id, **kwargs):
        calls.append(run_id)
        run.status = "completed"
        return run

    def faulty_finish(*args, **kwargs):
        writes.append((args, kwargs))
        if len(writes) == 1 or fault == "persistent":
            if fault == "lost_ack":
                finish(*args, **kwargs)
            elif fault == "cancel":
                queue.transition(run.run_id, "cancelled")
            raise TimeoutError("queue unavailable")
        return finish(*args, **kwargs)

    dispatcher = AgentTaskDispatcher(
        execution_repository=queue,
        run_repository=repository,
        orchestrator_factory=lambda _: SimpleNamespace(execute_dispatched_run=execute),
    )
    monkeypatch.setattr(queue, "finish", faulty_finish)
    monkeypatch.setattr(dispatcher, "_observe_settled", observed.append)
    dispatcher._execute_claim(claim, "worker")
    assert dispatcher._wake.is_set()
    assert calls == [run.run_id]
    assert len(writes) == 2 and writes[0] == writes[1]
    stored = queue.get(run.run_id)
    assert stored.execution_count == 1
    assert stored.state == {"persistent": "running", "cancel": "cancelled"}.get(fault, "succeeded")
    assert len(observed) == int(fault == "before_commit")
