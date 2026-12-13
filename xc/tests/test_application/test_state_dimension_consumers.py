"""Public task projections retain independent states from the original run ledger."""

import copy

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.application.agent_orchestrator.result_verification import (
    bind_execution_receipt,
    freeze_verification_contract,
    verify_step_result,
)
from app.application.agent_orchestrator.run_lifecycle import RunLifecycleMixin
from app.application.agent_orchestrator.run_models import (
    AgentRun,
    AgentStep,
    ToolCall,
    agent_run_from_dict,
)
from app.application.agent_orchestrator.run_repository import InMemoryAgentRunRepository
from app.application.agent_orchestrator.run_sql_repository import (
    SQLAlchemyAgentRunRepository,
    valid_control_update,
    valid_stream_tool_audit_update,
)
from app.application.agent_orchestrator.run_state_dimensions import STATE_DIMENSION_FIELDS
from app.application.agent_orchestrator.task_models import AgentTask, task_from_run
from app.application.agent_orchestrator.tool_spec import ToolActionSpecV2
from app.application.agent_orchestrator.trace_payloads import agent_node_output
from app.application.agent_orchestrator.unified_task import task_capabilities
from app.domain.task_lifecycle.results import STATE_DIMENSION_PROTOCOL


def _dimensions(payload):
    return {key: payload[key] for key in STATE_DIMENSION_FIELDS}


def _written_but_unverified():
    receipt = {"success": True, "execution_status": "committed", "receipt_id": "original-write"}
    step = AgentStep("write", "customer", "create", status="running")
    call = ToolCall(
        step.step_id,
        step.node_id,
        step.tool_id,
        step.action,
        status="running",
    )
    run = AgentRun(
        "owner",
        "write and independently verify",
        status="blocked",
        steps=[step],
        tool_calls=[call],
        metadata={
            "runtime_context": {"tenant_id": "tenant"},
        },
    )
    context = run.metadata["runtime_context"]
    spec = ToolActionSpecV2(
        step.tool_id,
        step.action,
        output_schema={"type": "object", "required": ["independent_record_id"]},
    )
    freeze_verification_contract(run, step, call, spec, context)
    step.status = call.status = "completed"
    step.output, call.output = receipt, copy.deepcopy(receipt)
    bind_execution_receipt(call)
    report = verify_step_result(run=run, step=step, call=call, context=context)
    assert report["status"] == "failed"
    assert report["code"] == "verification_output_schema_mismatch"
    return run


def test_run_ignores_forged_dimension_fields_and_reads_legacy_payloads():
    run = _written_but_unverified()
    expected = _dimensions(run.to_dict())
    assert expected["execution_status"] == "completed"
    assert expected["verification_status"] == "failed"
    for legacy in (False, True):
        payload = copy.deepcopy(run.to_dict())
        for key in STATE_DIMENSION_FIELDS:
            if legacy:
                payload.pop(key)
            else:
                payload[key] = "forged-success"
        restored = agent_run_from_dict(payload)
        assert _dimensions(restored.to_dict()) == expected
        assert restored.tool_calls[0].output == run.tool_calls[0].output


@pytest.mark.parametrize("storage", ["memory", "sqlite"])
def test_repository_keeps_execution_after_verification_failure(tmp_path, storage):
    engine = None
    if storage == "sqlite":
        engine = create_engine(f"sqlite:///{tmp_path / 'dimensions.sqlite3'}")
        repository = SQLAlchemyAgentRunRepository(session_factory=sessionmaker(bind=engine))
    else:
        repository = InMemoryAgentRunRepository()
    try:
        run = repository.save(_written_but_unverified())
        expected = _dimensions(run.to_dict())
        if engine is not None:
            url = engine.url
            engine.dispose()
            engine = create_engine(url)
            repository = SQLAlchemyAgentRunRepository(
                session_factory=sessionmaker(bind=engine), auto_create=False
            )
        restored = repository.get(run.run_id)
        task = repository.get_task(user_id=run.user_id, tenant_id="tenant", task_id=run.run_id)
        assert restored is not None and task is not None
        assert _dimensions(restored.to_dict()) == expected
        assert task.metadata["state_dimensions"] == {
            "state_protocol": STATE_DIMENSION_PROTOCOL,
            **expected,
        }
        assert _dimensions(task.to_dict()) == expected
        assert _dimensions(agent_node_output(restored, "write")["state_dimensions"]) == expected
        assert expected["execution_status"] == "completed"
        assert expected["verification_status"] == "failed"
        assert expected["delivery_status"] != "delivered"
    finally:
        if engine is not None:
            engine.dispose()


@pytest.mark.parametrize(
    "waiting,attention",
    [
        ("approval", "approval_required"),
        ("input", "input_required"),
        ("clarification", "input_required"),
        ("native_input", "input_required"),
        ("authorization", ""),
        ("native_auth", ""),
        ("generic", ""),
    ],
)
def test_only_explicit_input_and_approval_evidence_require_attention(waiting, attention):
    step = AgentStep("waiting", "customer", "create", status="waiting_user")
    run = AgentRun("owner", "waiting task", status="waiting_user", steps=[step])
    if waiting == "approval":
        run.metadata["task_model"] = {"approval": "required_before_first_tool"}
        run.add_event("task.approval_required", data={"step_id": step.step_id})
    elif waiting == "input":
        step.output = {"needs_user_input": True, "execution_state": "waiting_input"}
    elif waiting == "clarification":
        step.tool_id, step.action = "clarify", "ask"
    elif waiting == "native_input":
        run.metadata["xiaox_runtime"] = {"waiting_input": {"question": "which customer?"}}
    elif waiting == "authorization":
        step.output = {"requires_token": True, "execution_state": "waiting_auth"}
    elif waiting == "native_auth":
        run.final_output = {"xiaox_result": {"requires_token": True}}
    task = task_from_run(run).to_dict()
    assert task["approval_required"] is (waiting == "approval")
    progress = task["progress"]
    if waiting in {"authorization", "native_auth"}:
        assert progress["wait_reason"] == "authorization"
        assert progress["stage"] == "等待授权"
    elif attention == "input_required":
        assert progress["wait_reason"] == "input"
        assert progress["stage"] == "等待补充信息"
    elif waiting == "generic":
        assert progress["stage"] == "等待处理"
    assert task["attention_state"] == attention
    assert task_capabilities(run)["approve"] is (waiting == "approval")


@pytest.mark.parametrize("workspace_approval", [False, True])
def test_direct_approval_capability_matches_grant_entrypoint(workspace_approval):
    from app.application.agent_orchestrator.approval_grant import waiting_step

    step = AgentStep("write", "elt_import", "execute", risk="high", status="waiting_user")
    message = "Excel 导入产品库" if workspace_approval else "执行普通导入"
    run = AgentRun("owner", message, status="waiting_user", steps=[step])
    run.metadata["task_request"] = {"tool_id": "elt_import", "action": "execute"}
    # Workspace approval is still pending, but is not a direct run grant.
    assert task_from_run(run).to_dict()["approval_required"] is True
    assert (waiting_step(run) is not None) is (not workspace_approval)
    assert task_capabilities(run)["approve"] is (not workspace_approval)


def test_legacy_task_attention_does_not_manufacture_approval_evidence():
    task = AgentTask(
        "task", "owner", "legacy wait", status="waiting_user", attention_state="approval_required"
    )
    payload = task.to_dict()
    assert payload["attention_state"] == ""
    assert payload["approval_required"] is False
    assert _dimensions(payload) == dict.fromkeys(STATE_DIMENSION_FIELDS, "unknown")


@pytest.mark.parametrize("action", ["pause", "cancel"])
def test_control_cas_accepts_derived_state_change_but_not_changed_tool_evidence(action):
    previous = AgentRun("owner", "running task", status="running")
    candidate = copy.deepcopy(previous)
    RunLifecycleMixin._mark_controlled(candidate, action)
    if action == "pause":
        candidate.metadata["control"]["resume_status"] = "running"
    assert valid_control_update(candidate, previous)
    candidate.final_output["receipt"] = {"success": True, "receipt_id": "forged-write"}
    assert not valid_control_update(candidate, previous)


def test_tool_audit_cas_allows_observation_only():
    previous = AgentRun("owner", "running task", status="running")
    candidate = copy.deepcopy(previous)
    candidate.metadata["stream_tool_audit"] = [
        {"sequence": 1, "record": {"success": True, "execution_status": "committed"}}
    ]
    candidate.add_event("tool.receipt_observed")
    assert valid_stream_tool_audit_update(candidate, previous)
    candidate.metadata["verification"] = {"status": "verified", "accepted": True}
    assert not valid_stream_tool_audit_update(candidate, previous)
