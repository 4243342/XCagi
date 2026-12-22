"""Original SQL controls and source readback for frozen child contracts.

Fixtures are synthetic SQLite business records, not production acceptance.
"""

from __future__ import annotations

import copy
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from app.application.agent_orchestrator.run_audit_scope import (
    attach_child_result,
    project_child_results,
)
from app.application.agent_orchestrator.run_lifecycle import (
    _CANCEL_PROPAGATION_KEY,
    RunLifecycleMixin,
    reconcile_cancelled_subtasks,
    requires_retry_reconciliation,
)
from app.application.agent_orchestrator.run_models import AgentRun, AgentStep, ToolCall
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.task_context import apply_task_context
from app.application.agent_orchestrator.task_execution_sql_repository import (
    SQLAlchemyTaskExecutionRepository,
)
from app.db.models.agent import AgentRunRecord, AgentTaskCommandRecord
from app.domain.task_lifecycle.subtask_contract import SubtaskContractError
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.task_admission import admission_sessions as admission_sessions


class Lifecycle(RunLifecycleMixin):
    def __init__(self, repository):
        self._repo = repository

    @staticmethod
    def _release_browser_run_resources(run, *, runtime_context=None):
        pass


def _run(task_id, *, parent=None, context=None, status="queued", prepare=True):
    scope = {"user_id": "7", "tenant_id": "7", **(context or {})}
    scope["task_id"] = task_id
    if parent is not None:
        scope.update(
            parent_run_id=parent.run_id,
            parent_task_id=parent.metadata["task_context"]["task_id"],
            root_run_id=parent.metadata["task_context"]["root_run_id"],
            employee_id="finance-employee",
        )
    run = AgentRun(
        user_id=str(scope["user_id"]),
        message=f"Complete {task_id}",
        status=status,
        metadata={"runtime_context": scope},
    )
    apply_task_context(run, scope)
    if parent is not None and prepare:
        from app.application.agent_orchestrator.subtask_contracts import prepare_subtask_contract

        prepare_subtask_contract(run, lambda run_id: parent if run_id == parent.run_id else None)
    return run


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'contract-controls.sqlite'}")
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    runs = SQLAlchemyAgentRunRepository(session_factory=factory)
    queue = SQLAlchemyTaskExecutionRepository(session_factory=factory)
    monkeypatch.setattr(
        "app.application.agent_orchestrator.task_execution_repository.get_task_execution_repository",
        lambda: queue,
    )
    try:
        yield SimpleNamespace(runs=runs, queue=queue, factory=factory, engine=engine)
    finally:
        engine.dispose()


def _publish(ledger, parent, children):
    ledger.runs.save(parent)
    for child in children:
        ledger.runs.save(child)
        ledger.queue.enqueue(child)
        assert attach_child_result(parent, child)
    ledger.runs.save(parent)
    ledger.queue.enqueue(parent)


@pytest.mark.parametrize("damage", ["conflict", "missing", "invalid", "budget_missing", "charged"])
def test_sibling_admission_refreshes_once_and_preserves_failure_order(admission_sessions, damage):
    from app.application.agent_orchestrator.subtask_contract_sql import bind_new_subtask

    runs = SQLAlchemyAgentRunRepository(session_factory=admission_sessions)
    budget = damage in {"budget_missing", "charged"}
    parent = _run("parent", context={"ai_cost_budget_units": 0} if budget else {})
    runs.save(parent)
    for task in ("first", "second"):
        runs.save(_run(task, parent=parent))
    children = runs.get(parent.run_id).metadata["child_results"]
    first, second = children
    task = children[first]["task_id"] if damage == "conflict" else "third"
    candidate = _run(task, parent=parent)
    reads = []
    with admission_sessions() as db:
        stale = db.get(AgentRunRecord, second)
        original = db.query(AgentRunRecord).filter_by(run_id=second)
        if damage == "invalid":
            original.update({AgentRunRecord.payload_json: "{}"}, synchronize_session=False)
        elif not budget:
            original.delete(synchronize_session=False)

        @event.listens_for(db.connection(), "before_cursor_execute")
        def capture(_conn, _cursor, sql, params, *_):
            values = tuple(params.values()) if isinstance(params, dict) else params
            if sql.startswith("SELECT") and {first, second}.intersection(values):
                reads.append(values)
                # Change SQL after identity admission but before the cost read.
                if budget and len(reads) == 2:
                    if damage == "budget_missing":
                        original.delete(synchronize_session=False)
                    else:
                        data = json.loads(stale.payload_json)
                        data["metadata"]["ai_cost_units_total"] = 1
                        original.update({"payload_json": json.dumps(data)}, synchronize_session=False)

        with pytest.raises(SubtaskContractError) as exc:
            bind_new_subtask(db, runs, candidate)
        assert exc.value.code == {
            "conflict": "subtask_identity_conflict",
            "charged": "subtask_budget_exceeded",
            "budget_missing": "subtask_budget_unknown",
        }.get(damage, "subtask_receipt_unavailable")
        assert reads == [(first, stale.run_id)] * (2 if budget else 1)


def test_child_cost_groups_aliases_per_task_using_independent_maxima():
    from app.application.agent_orchestrator.subtask_contracts import unaccounted_child_budget

    parent = _run("parent")
    children = [
        _run(task, parent=parent, context={"ai_cost_budget_units": 80}) for task in ("a", "b")
    ]
    runs = {child.run_id: child for child in children}
    parent.metadata["child_results"] = dict.fromkeys(runs)
    parent.metadata["xiaox_runtime"] = {
        "calls": {
            "a": {"child_task_id": "a", "accounted_cost_units": 25, "reservation_units": 5},
            "alias": {"child_task_id": "a", "accounted_cost_units": 5, "reservation_units": 15},
            "b": {"child_task_id": "b", "reservation_units": 10},
            "unrelated": {"child_task_id": [], "reservation_units": -1},
        }
    }
    assert unaccounted_child_budget(parent, runs.get) == 40 + 70


def test_same_employee_children_and_nested_runs_cancel_in_original_sql_after_reopen(ledger):
    parent = _run("parent")
    first = _run("child-a", parent=parent)
    second = _run("child-b", parent=parent)
    nested = _run("grandchild", parent=first)
    _publish(ledger, parent, [first, second])
    _publish(ledger, first, [nested])
    # New repository objects use only the original SQL records.
    ledger.engine.dispose()
    runs = SQLAlchemyAgentRunRepository(session_factory=ledger.factory)
    service = Lifecycle(runs)
    assert service.cancel_run(parent.run_id, requested_by="7").status == "cancelled"
    for run in (parent, first, second, nested):
        stored = runs.get(run.run_id)
        assert stored.status == "cancelled"
        assert ledger.queue.get(run.run_id).state == "cancelled"
        assert runs.latest_task_control(run.run_id).status == "applied"
        assert stored.metadata["task_context"]["task_id"] == run.metadata["task_context"]["task_id"]
    identities = [child.metadata["subtask_contract"]["task_id"] for child in (first, second)]
    assert len(set(identities)) == 2
    before = {run.run_id: runs.get(run.run_id).to_dict() for run in (parent, first, second, nested)}
    service.cancel_run(parent.run_id, requested_by="7")
    assert before == {run_id: runs.get(run_id).to_dict() for run_id in before}


@pytest.mark.parametrize("drift", ["owner", "tenant", "mod", "parent", "contract"])
def test_cancel_cannot_cross_a_changed_scope_or_unbound_child(ledger, monkeypatch, drift):
    parent = _run("parent")
    child = _run("child", parent=parent)
    _publish(ledger, parent, [child])
    original_get = ledger.runs.get
    before = original_get(child.run_id).to_dict()
    if drift == "owner":
        child.user_id = "99"
    elif drift == "tenant":
        child.metadata["runtime_context"]["tenant_id"] = "99"
    elif drift == "mod":
        child.metadata["runtime_context"]["mod_id"] = "different-mod"
    elif drift == "parent":
        child.metadata["runtime_context"]["parent_run_id"] = "another-parent"
    else:
        child.metadata["subtask_contract"]["employee_id"] = "different-employee"
    monkeypatch.setattr(
        ledger.runs,
        "get",
        lambda run_id: copy.deepcopy(child) if run_id == child.run_id else original_get(run_id),
    )
    assert Lifecycle(ledger.runs).cancel_run(parent.run_id, requested_by="7").status == "cancelled"
    assert original_get(child.run_id).to_dict() == before
    assert ledger.runs.latest_task_control(child.run_id) is None


def test_registered_xiaox_call_is_a_cancel_link_without_a_display_snapshot(ledger):
    parent = _run("parent")
    child = _run("child", parent=parent)
    parent.metadata["xiaox_runtime"] = {
        "calls": {"call-1": {"child_run_id": child.run_id, "child_task_id": "child"}}
    }
    ledger.runs.save(parent)
    ledger.runs.save(child)
    Lifecycle(ledger.runs).cancel_run(parent.run_id, requested_by="7")
    assert ledger.runs.get(child.run_id).status == "cancelled"


def test_active_child_receives_control_and_unknown_effect_is_never_relabelled(ledger):
    parent = _run("parent")
    active = _run("active", parent=parent, status="running")
    active.metadata["execution"] = {"state": "active"}
    unknown = _run("uncertain", parent=parent, status="unknown")
    unknown.metadata["recovery"] = {"state": "manual_reconciliation_required"}
    unknown.final_output = {"reconciliation_required": True, "operation_id": "original-effect"}
    _publish(ledger, parent, [active, unknown])
    before = ledger.runs.get(unknown.run_id).to_dict()
    Lifecycle(ledger.runs).cancel_run(parent.run_id, requested_by="7")
    assert ledger.runs.get(active.run_id).status == "running"
    assert ledger.runs.latest_task_control(active.run_id).status == "requested"
    assert ledger.runs.get(unknown.run_id).to_dict() == before
    assert requires_retry_reconciliation(ledger.runs.get(unknown.run_id))
    assert ledger.runs.latest_task_control(unknown.run_id) is None


def test_changed_parent_goal_does_not_prevent_cancelling_its_original_children(ledger):
    parent = _run("parent")
    child = _run("child", parent=parent)
    _publish(ledger, parent, [child])
    parent.message = "The original goal has been superseded"
    ledger.runs.save(parent)
    Lifecycle(ledger.runs).cancel_run(parent.run_id, requested_by="7")
    assert ledger.runs.get(child.run_id).status == "cancelled"


def test_cancel_blocked_parent_reaches_original_same_task_continuation(ledger):
    from app.application.agent_orchestrator.subtask_contracts import validate_subtask_binding

    parent = _run("continuing-task", status="blocked")
    ledger.runs.save(parent)
    child = _run(
        "continuing-task",
        parent=parent,
        context={"task_attempt": 2},
        status="waiting_user",
    )
    ledger.runs.save(child)
    ledger.queue.enqueue(child)
    assert child.metadata["subtask_contract"]["relation"] == "continuation"
    Lifecycle(ledger.runs).cancel_run(parent.run_id, requested_by="7")
    assert ledger.runs.get(parent.run_id).status == "cancelled"
    assert ledger.runs.get(child.run_id).status == "cancelled"
    assert ledger.queue.get(child.run_id).state == "cancelled"
    with pytest.raises(SubtaskContractError, match="原任务续办身份或前次执行状态已变化"):
        validate_subtask_binding(ledger.runs.get(child.run_id), ledger.runs.get(parent.run_id))


@pytest.mark.parametrize("crash_at", ["before_traversal", "after_child_control"])
def test_cancel_propagation_recovers_original_command_after_crash(ledger, monkeypatch, crash_at):
    parent = _run("cancel-root")
    waiting = _run("waiting-child", parent=parent, status="waiting_user")
    unknown = _run("unknown-child", parent=parent, status="unknown")
    unknown.metadata.update(
        non_retryable=True, recovery={"state": "manual_reconciliation_required"}
    )
    unknown.final_output = {"operation_id": "original-effect", "reconciliation_required": True}
    grandchild = _run("waiting-grandchild", parent=waiting, status="paused")
    _publish(ledger, parent, [waiting, unknown])
    _publish(ledger, waiting, [grandchild])
    original_unknown = ledger.runs.get(unknown.run_id).to_dict()
    service = Lifecycle(ledger.runs)
    cancel = service._cancel_run_only

    def interrupted(run_id, **kwargs):
        result = cancel(run_id, **kwargs)
        if run_id == waiting.run_id:
            raise ConnectionError("stopped after original child control committed")
        return result

    def before_traversal(*args, **kwargs):
        raise ConnectionError("stopped after original parent control committed")

    monkeypatch.setattr(
        service,
        "_cancel_bound_children" if crash_at == "before_traversal" else "_cancel_run_only",
        before_traversal if crash_at == "before_traversal" else interrupted,
    )
    with pytest.raises(ConnectionError, match="original"):
        service.cancel_run(parent.run_id, requested_by="7")
    command = ledger.runs.latest_task_control(parent.run_id)
    assert command.status == "applied"
    ledger.engine.dispose()
    reopened = SQLAlchemyAgentRunRepository(session_factory=ledger.factory)
    assert reconcile_cancelled_subtasks(repository=reopened) > 0
    for run in (parent, waiting, grandchild):
        assert reopened.get(run.run_id).status == "cancelled"
        assert ledger.queue.get(run.run_id).state == "cancelled"
    assert reopened.get(unknown.run_id).to_dict() == original_unknown
    assert reopened.latest_task_control(unknown.run_id) is None
    assert reopened.latest_task_control(parent.run_id).command_id == command.command_id
    assert (
        reopened.latest_task_control(parent.run_id).metadata["cancel_propagation"]["state"]
        == "complete"
    )
    with ledger.factory() as db:
        assert db.query(AgentTaskCommandRecord).count() == 3


def test_cancel_traversal_resumes_bounded_batches_without_restarting_the_tree(ledger, monkeypatch):
    from app.application.agent_orchestrator import run_lifecycle

    monkeypatch.setattr(run_lifecycle, "_CANCEL_PROPAGATION_BATCH", 2)
    parent = _run("cancel-root")
    children = [_run(f"child-{index}", parent=parent) for index in range(7)]
    _publish(ledger, parent, children)
    grandchildren = [_run(f"grandchild-{index}", parent=children[0]) for index in range(3)]
    _publish(ledger, children[0], grandchildren)
    all_runs = [parent, *children, *grandchildren]
    Lifecycle(ledger.runs).cancel_run(parent.run_id, requested_by="7")
    original_command = ledger.runs.latest_task_control(parent.run_id)
    assert original_command.metadata["cancel_propagation"]["state"] == "pending"
    assert any(ledger.runs.get(child.run_id).status != "cancelled" for child in children)
    cursor = {}
    for _ in range(64):
        # A new repository proves the batch uses persisted command cursors.
        reopened = SQLAlchemyAgentRunRepository(session_factory=ledger.factory)
        reconcile_cancelled_subtasks(repository=reopened, cursor=cursor, limit=1)
        if (
            all(reopened.get(run.run_id).status == "cancelled" for run in all_runs)
            and reopened.latest_task_control(parent.run_id).metadata["cancel_propagation"]["state"]
            == "complete"
        ):
            break
    else:
        pytest.fail("bounded cancellation did not finish the original tree")
    assert reopened.latest_task_control(parent.run_id).command_id == original_command.command_id
    with ledger.factory() as db:
        assert db.query(AgentTaskCommandRecord).count() == len(all_runs)


def _waiting_child(ledger):
    parent = _run("cancel-root")
    child = _run("waiting-child", parent=parent)
    _publish(ledger, parent, [child])
    return parent, child


def _cancel_root(ledger):
    parent, child = _waiting_child(ledger)
    service = Lifecycle(ledger.runs)
    service._cancel_run_only(parent.run_id, requested_by="7")
    return parent, child, service, ledger.runs.latest_task_control(parent.run_id)


def test_late_pause_cannot_publish_after_cancelled_run(ledger):
    from app.application.agent_orchestrator.task_execution_models import (
        ExecutionControlConflict,
    )

    parent, _, _, original = _cancel_root(ledger)

    with pytest.raises(ExecutionControlConflict):
        ledger.runs.request_task_control(parent.run_id, "pause", requested_by="7")

    latest = ledger.runs.latest_task_control(parent.run_id)
    assert latest.command_id == original.command_id
    assert latest.action == "cancel"
    with ledger.factory() as db:
        assert db.query(AgentTaskCommandRecord).filter_by(run_id=parent.run_id).count() == 1


def test_cancel_sweep_ignores_later_invalid_pause_only_after_root_cancelled(ledger):
    parent, child, service, cancel = _cancel_root(ledger)
    assert service._save_cancel_progress(cancel, [{"run_id": parent.run_id, "after": ""}])
    with ledger.factory() as db:
        db.add(
            AgentTaskCommandRecord(
                command_id="zz-late-invalid-pause",
                task_id=cancel.task_id,
                run_id=parent.run_id,
                action="pause",
                status="rejected",
                requested_by="7",
                metadata_json="{}",
                created_at=cancel.created_at,
                applied_at=cancel.created_at,
            )
        )
        db.commit()

    reopened = SQLAlchemyAgentRunRepository(session_factory=ledger.factory)
    assert reconcile_cancelled_subtasks(repository=reopened, limit=1) == 1
    assert reopened.get(child.run_id).status == "cancelled"
    latest_cancel = reopened.latest_task_control(parent.run_id)
    # The rejected pause remains the latest arbitrary audit row, but cannot hide
    # the cancelled root's authoritative cancel for propagation.
    assert latest_cancel.command_id == "zz-late-invalid-pause"
    with ledger.factory() as db:
        original = db.get(AgentTaskCommandRecord, cancel.command_id)
        progress = json.loads(original.metadata_json)[_CANCEL_PROPAGATION_KEY]
        assert progress["state"] == "complete"
        assert db.get(AgentTaskCommandRecord, "zz-late-invalid-pause").status == "rejected"


def test_cancel_sweep_still_yields_to_a_later_valid_cancel(ledger):
    parent, child, service, first = _cancel_root(ledger)
    assert service._save_cancel_progress(first, [{"run_id": parent.run_id, "after": ""}])
    second = ledger.runs.request_task_control(parent.run_id, "cancel", requested_by="7")

    assert reconcile_cancelled_subtasks(repository=ledger.runs) == 1
    assert ledger.runs.get(child.run_id).status == "cancelled"
    assert (
        ledger.runs.latest_cancel_propagation_control(parent.run_id).command_id == second.command_id
    )
    assert ledger.runs.latest_task_control(parent.run_id).command_id == second.command_id


def test_superseded_cancel_cannot_apply_or_continue_against_new_control(ledger):
    parent, child = _waiting_child(ledger)
    previous = ledger.runs.get(parent.run_id)
    cancel = ledger.runs.request_task_control(parent.run_id, "cancel", requested_by="7")
    candidate = copy.deepcopy(previous)
    Lifecycle._mark_controlled(candidate, "cancel", requested_by="7", command_id=cancel.command_id)
    pause = ledger.runs.request_task_control(parent.run_id, "pause", requested_by="7")
    assert not ledger.runs.save_control_if_unchanged(candidate, previous)
    Lifecycle(ledger.runs)._cancel_run_only(
        parent.run_id, requested_by="7", command_id=cancel.command_id
    )
    Lifecycle(ledger.runs)._cancel_bound_children(
        parent.run_id, requested_by="7", command_id=cancel.command_id
    )
    assert reconcile_cancelled_subtasks(repository=ledger.runs) == 0
    assert ledger.runs.latest_task_control(parent.run_id).command_id == pause.command_id
    assert ledger.runs.get(parent.run_id).to_dict() == previous.to_dict()
    assert ledger.runs.get(child.run_id).status == "queued"
    assert ledger.runs.latest_task_control(child.run_id) is None


def test_new_control_published_during_cancel_cas_keeps_original_child_untouched(
    ledger, monkeypatch
):
    parent, child = _waiting_child(ledger)
    save = ledger.runs.save_control_if_unchanged
    observed = []

    def concurrent_pause(candidate, previous):
        observed.append(candidate.metadata["control"]["command_id"])
        ledger.runs.request_task_control(parent.run_id, "pause", requested_by="7")
        return save(candidate, previous)

    monkeypatch.setattr(ledger.runs, "save_control_if_unchanged", concurrent_pause)
    result = Lifecycle(ledger.runs).cancel_run(parent.run_id, requested_by="7")
    assert result.status == "queued" and len(observed) == 1
    assert ledger.runs.latest_task_control(parent.run_id).action == "pause"
    assert ledger.runs.get(child.run_id).status == "queued"
    assert ledger.runs.latest_task_control(child.run_id) is None
    with ledger.factory() as db:
        assert db.get(AgentTaskCommandRecord, observed[0]).status == "superseded"


@pytest.mark.parametrize(
    "claim", ["no_steps", "unverified_write", "contract_changed", "goal_changed"]
)
def test_child_cannot_promote_a_success_claim_into_parent_completion(claim):
    parent = _run("parent")
    child = _run("child", parent=parent, status="completed")
    child.final_output = {"node_outputs": {}, "success": True, "verified": True}
    assert attach_child_result(parent, child)
    if claim == "unverified_write":
        child.steps.append(
            AgentStep(
                "write",
                "finance",
                "create_transaction",
                status="completed",
                output={"success": True},
            )
        )
    elif claim == "contract_changed":
        child.metadata["subtask_contract"]["output_schema"] = {}
    elif claim == "goal_changed":
        parent.message = "Changed goal"
    result = project_child_results(parent, lambda _: child)[child.run_id]
    assert result["success"] is False
    assert result["execution_state"] == "unknown"
    assert result["final_output"] == {}
    assert result["requires_reconciliation"] is True


@pytest.fixture
def verified_finance_child(trusted_actor):
    from app.application.agent_orchestrator.result_verification import (
        bind_execution_receipt,
        freeze_verification_contract,
        verify_step_result,
    )
    from app.application.agent_orchestrator.subtask_contracts import prepare_subtask_contract
    from app.application.agent_orchestrator.task_background import task_execution_context
    from app.application.agent_orchestrator.tool_spec import get_tool_action_spec
    from app.application.finance_app_service import FinanceAppService
    from app.application.workflow.workflow_types import PlanGraph, WorkflowNode, plan_to_dict
    from app.infrastructure.tenant_scope import owned_tenant_scope

    actor = trusted_actor(role="finance", permissions=["tool.finance.ledger_query"])
    parent = _run("parent", context=actor.context)
    child = _run("child", parent=parent, context=actor.context, prepare=False)
    params = {"transaction_type": "revenue", "amount": 1200.07, "counterparty_name": "Original"}
    step = AgentStep("write", "finance", "create_transaction", params=copy.deepcopy(params))
    call = ToolCall(
        step.step_id, step.node_id, step.tool_id, step.action, params=copy.deepcopy(params)
    )
    child.steps, child.tool_calls = [step], [call]
    plan = PlanGraph(
        plan_id="finance-child",
        intent="Create one original transaction",
        nodes=[WorkflowNode(step.node_id, step.tool_id, step.action, params=copy.deepcopy(params))],
    )
    child.plan_id = plan.plan_id
    child.metadata["plan"] = plan_to_dict(plan)
    prepare_subtask_contract(child, lambda _: parent)
    context = {
        **child.metadata["runtime_context"],
        **task_execution_context(child, step),
        "run_id": child.run_id,
        "step_id": step.step_id,
        "node_id": step.node_id,
    }
    freeze_verification_contract(
        child, step, call, get_tool_action_spec(step.tool_id, step.action), context
    )
    with owned_tenant_scope(actor.tenant_id):
        output = FinanceAppService().create_transaction(params)
    assert output["success"] is True
    call.status, call.output = "completed", copy.deepcopy(output)
    step.status, step.output = "completed", copy.deepcopy(output)
    bind_execution_receipt(call)
    report = verify_step_result(run=child, step=step, call=call, context=context)
    assert report["accepted"] is True, report
    child.status = "completed"
    child.final_output = {"node_outputs": {step.node_id: copy.deepcopy(output)}}
    assert attach_child_result(parent, child)
    return actor, parent, child


def test_fresh_finance_sql_readback_rejects_later_source_drift(verified_finance_child):
    from app.db.models import FinancialTransaction
    from app.infrastructure.tenant_scope import owned_tenant_scope

    actor, parent, child = verified_finance_child
    original = copy.deepcopy(child.to_dict())
    # No admin_employee_id is needed for a separately contracted professional.
    accepted = project_child_results(
        parent, lambda _: copy.deepcopy(child), require_verified_completion=True
    )
    assert accepted[child.run_id]["success"] is True
    assert accepted[child.run_id]["task_id"] == "child"
    assert child.to_dict() == original
    with owned_tenant_scope(actor.tenant_id), actor.factory.begin() as db:
        db.get(
            FinancialTransaction, child.steps[0].output["data"]["id"]
        ).counterparty_name = "Changed"
    result = project_child_results(parent, lambda _: copy.deepcopy(child))[child.run_id]
    assert result["success"] is False
    assert result["requires_reconciliation"] is True
    assert child.to_dict() == original


@pytest.mark.parametrize(
    "fault", ["schema", "data", "revoke", "extra_artifact", "invented_artifact"]
)
def test_original_call_does_not_validate_forged_final_payload_or_revoked_owner(
    verified_finance_child, fault
):
    actor, parent, child = verified_finance_child
    if fault == "schema":
        child.final_output["node_outputs"] = []
    elif fault == "data":
        child.final_output["node_outputs"]["write"]["data"]["amount"] = 999999
    elif fault in {"extra_artifact", "invented_artifact"}:
        from app.application.agent_orchestrator.run_models import AgentArtifact

        artifact = AgentArtifact(
            artifact_type="file",
            name="invented.xlsx",
            uri=f"/api/agent/runs/{child.run_id}/artifacts/fake",
            metadata={"sha256": "a" * 64, "size_bytes": 1},
        )
        child.final_output["artifacts"] = [artifact.to_dict()]
        if fault == "invented_artifact":
            child.artifacts = [artifact]
    else:
        from app.db.models.user import Session as UserSession

        with actor.factory.begin() as db:
            db.delete(db.get(UserSession, actor.session_row_id))
    result = project_child_results(parent, lambda _: copy.deepcopy(child))[child.run_id]
    assert result["success"] is False
    assert result["final_output"] == {}
