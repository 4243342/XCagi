"""Worker receipts and timed-child recovery tests split from the dispatcher suite."""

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
from tests.fixtures import dispatcher_scenarios as scenarios
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.test_application.test_agent_task_admission import (
    admission_sessions as admission_sessions,
)


@pytest.fixture
def actor(trusted_actor):
    return trusted_actor()


def _queued_run(actor, task_id: str, *, idempotent: bool = True) -> AgentRun:
    run = AgentRun(user_id=str(actor.user_id), message=task_id, status="queued")
    run.metadata["runtime_context"] = dict(actor.context)
    run.metadata["task_context"] = {"task_id": task_id, "attempt": 1}
    run.steps.append(
        AgentStep(
            node_id="query",
            tool_id="business_db",
            action="read",
            params={"entity": "customers", "keyword": task_id},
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
                    params={"entity": "customers", "keyword": task_id},
                    risk="low",
                    idempotent=True,
                )
            ],
        )
    )
    return run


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
        self.release.wait(timeout=3)
        with self._lock:
            self.active -= 1
        return {"success": True, "data": []}


def _stub_recovery_scans(monkeypatch, first):
    delivered = threading.Event()
    counts = dict.fromkeys(("goal", "verification", "outcome", "xiaox", "delivery"), 0)
    scans = (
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
    return (delivered, counts)


@pytest.mark.parametrize("open_effect", [False, True])
@pytest.mark.parametrize("fault", [AssertionError, TimeoutError])
def test_worker_assertion_persists_matching_run_task_and_queue(monkeypatch, actor, open_effect, fault):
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
        raise fault("workflow initialization failed")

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
        trusted_actor, monkeypatch, tmp_path, ledger_factory=admission_sessions, runtime_config={}
    )
    scenarios._assert_time_ledger_dialect(setup, request)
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

        def dispatch(tool, action, params):
            clock[0] += 5.0
            return {"success": True, "data": [{"unit_name": params["keyword"]}]}

        from app.application.agent_orchestrator import verification_readback

        monkeypatch.setattr(
            verification_readback,
            "verify_independent_result",
            lambda **_kwargs: {
                "status": "verified",
                "code": "result_verified",
                "checks": [
                    {
                        "check_id": "business_read",
                        "status": "passed",
                        "source": "business_db",
                        "evidence": {"scope": "independent_read"},
                    }
                ],
            },
        )
        monkeypatch.setattr(
            "app.application.facades.tools_facade.execute_registered_workflow_tool", dispatch
        )
        completed = setup.bridge.orchestrator.execute_dispatched_run(child.run_id)
        assert completed.status == "completed", completed.to_dict()
        assert completed.tool_calls[0].status == "completed"
        assert completed.tool_calls[0].metadata["verification"]["status"] == "verified"
    before = setup.store.repository.get(child.run_id)
    calls = [call.to_dict() for call in before.tool_calls]
    assert before.metadata["execution"]["active_time"]["segments"]
    assert setup.store.get(setup.run.run_id).metadata["active_seconds"] == 7.0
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
        child.run_id: {"reason": "missing_execution_intervals", "parent_call_id": "deferred-read"}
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


@pytest.mark.parametrize("uncertain_effect", [False, True])
def test_pending_debit_refund_reconciliation_preserves_original_key(
    admission_sessions, monkeypatch, uncertain_effect
):
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_orchestrator.run_usage import (
        RunUsageLedger,
        reconcile_pending_tool_refunds,
    )

    repository = SQLAlchemyAgentRunRepository(session_factory=admission_sessions)
    run = AgentRun(user_id="refund-owner", message="refund recovery", status="failed")
    call = ToolCall(
        step_id="step",
        node_id="node",
        tool_id="business_db",
        action="read",
        status="failed",
        cost_units=2,
        error="tool failed",
        output={"success": False, "outcome_unknown": uncertain_effect},
    )
    key = f"{run.run_id}:{call.call_id}:tool_call"
    call.metadata["usage_ledger"] = {"status": "recorded", "usage_key": key}
    call.metadata["wallet_refund"] = {"status": "debit_pending"}
    run.tool_calls.append(call)
    run.metadata["tool_usage_refund_status"] = "debit_pending"
    RunUsageLedger.append_llm_summary_to_final_output(run)
    assert run.final_output["tool_usage_refund_status"] == "debit_pending"
    assert run.final_output["tool_usage_refund_count"] == 0
    repository.save(run)

    requests = []

    def refund(**kwargs):
        requests.append(kwargs["refund_key"])
        return {"refund": {"status": "refunded", "cost_units": 2}}

    monkeypatch.setattr("app.infrastructure.billing.model_usage.refund_tool_usage", refund)
    cursor = {}
    changed = reconcile_pending_tool_refunds(
        repository=repository, cursor=cursor, stopped=lambda: False
    )
    assert changed == (0 if uncertain_effect else 1)
    assert requests == ([] if uncertain_effect else [f"{key}:refund"])
    saved = repository.get(run.run_id)
    assert saved is not None
    assert saved.status == "failed"
    assert saved.tool_calls[0].metadata["wallet_refund"]["status"] == (
        "debit_pending" if uncertain_effect else "refunded"
    )
    assert reconcile_pending_tool_refunds(
        repository=repository, cursor=cursor, stopped=lambda: False
    ) == 0
    assert requests == ([] if uncertain_effect else [f"{key}:refund"])
    if not uncertain_effect:
        assert saved.final_output["tool_usage_refund_count"] == 1
        assert saved.final_output["tool_usage_refund_cost_units_total"] == 2
