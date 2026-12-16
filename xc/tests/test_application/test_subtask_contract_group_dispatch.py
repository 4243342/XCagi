"""Group work orders enter the original SQL graph and never trust chat completion."""

from __future__ import annotations

import asyncio
import copy
import json

import pytest

from app.application.agent_orchestrator.approval_grant import issue_approval_grant
from app.application.ai_group_chat_service import AiGroupChatService
from app.application.group_chat.employee_registry import group_runtime_turn
from app.application.group_chat.work_dispatch import GROUP_CONTRACT_PROTOCOL
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_goal_review import cite_review_sources
from tests.fixtures.xiaox_http_runtime import dynamic_chat_runtime as dynamic_chat_runtime
from tests.fixtures.xiaox_http_runtime import fixture_goal_review
from tests.fixtures.xiaox_http_runtime import pre_receipt as pre_receipt
from tests.fixtures.xiaox_http_runtime import runtime_entry as runtime_entry
from tests.test_application.test_super_employee_canonical import core as core


def _service(tmp_path, context):
    async def completion(_messages):
        return {"success": True, "content": "由原合同任务执行并独立验收"}

    return AiGroupChatService(
        storage_root=tmp_path / "group",
        completion_fn=completion,
        department_loader=lambda: {},
        employee_loader=lambda: [],
        runtime_context=context,
    )


def _root(repository, service, result):
    order = next(
        row
        for row in service._read_messages()
        if row.get("kind") == "work_order"
        and row["work_order_id"] == result["work_orders"][0]["work_order_id"]
    )
    task = repository.get_task(
        user_id=str(order["user_id"]),
        task_id=order["payload"]["task_id"],
        tenant_id=str(service._work_dispatch.runtime_context["tenant_id"]),
    )
    assert task is not None, result
    return order, repository.get(task.active_run_id)


def _approve(repository, run, actor, context):
    from app.application.agent_orchestrator.approval_transaction import approve_and_enqueue
    from app.application.agent_orchestrator.task_execution_repository import (
        get_task_execution_repository,
    )

    queue = get_task_execution_repository()
    grant = issue_approval_grant(run, principal_id=str(actor.user_id))
    approved = approve_and_enqueue(
        repository,
        queue,
        run_id=run.run_id,
        token=grant["grant"],
        principal_id=str(actor.user_id),
        runtime_context=context,
    )
    assert approved.status == "queued"
    return _drain_original(repository, queue, run.run_id)


def _drain_original(repository, queue, run_id):
    from app.application.agent_orchestrator.task_dispatcher import AgentTaskDispatcher

    owner = "original-group-worker"
    claim = queue.claim(owner, lease_seconds=120, run_id=run_id)
    assert claim is not None
    AgentTaskDispatcher(run_repository=repository, execution_repository=queue)._execute_claim(
        claim, owner
    )
    return repository.get(run_id)


def _started_super_group(core):
    service, group = core.group_service, core.group
    service.add_member(
        user_id=core.actor.user_id,
        group_id=group["id"],
        member={"employee_id": "codex-super-employee", "name": "Codex"},
    )
    result = asyncio.run(
        service.post_message(
            user_id=core.actor.user_id,
            group_id=group["id"],
            text="核对原交付",
            mentions=["codex-super-employee"],
            dispatch=True,
        )
    )
    order, parent = _root(core.repo, service, result)
    assert parent.status == "queued" and not parent.tool_calls
    parent = _drain_original(core.repo, core.queue, parent.run_id)
    if parent.status == "waiting_user":
        parent = _approve(core.repo, parent, core.actor, core.context)
    parent = core.repo.get(parent.run_id)
    return order, parent


def _pending_super_group(core):
    order, parent = _started_super_group(core)
    assert len(parent.metadata.get("child_results") or {}) == 1, parent.to_dict()
    child = core.repo.get(next(iter(parent.metadata["child_results"])))
    return order, parent, child


def _observation_context(parent):
    from app.application.agent_orchestrator.task_background import task_execution_context

    step = parent.steps[0]
    return {
        **parent.metadata["runtime_context"],
        **task_execution_context(parent, step),
        "run_id": parent.run_id,
        "step_id": step.step_id,
        "node_id": step.node_id,
    }


@pytest.fixture
def super_group(core, trusted_actor, local_tools, monkeypatch, tmp_path):
    from app.application.agent_orchestrator.task_execution_sql_repository import (
        SQLAlchemyTaskExecutionRepository,
    )
    from app.application.group_chat.employee_transport import EmployeeTransport
    from app.application.super_employee import canonical
    from app.application.super_employee.profiles import (
        CLAUDE_PROFILE,
        CODEX_PROFILE,
        CURSOR_PROFILE,
    )
    from app.application.super_employee_service import SuperEmployeeService
    from app.db.models.user import Session as UserSession
    from app.fastapi_routes.domains.agent.route_support import request_runtime_context

    core.actor = trusted_actor(role="admin", tier="admin", tenant_id=7)
    with core.actor.factory.begin() as db:
        session = db.get(UserSession, core.actor.session_row_id)
        session.account_kind, session.market_is_admin = "admin", True
    core.context = {**request_runtime_context(core.actor.request), "force_cli_direct": True}
    assert str(core.context.get("tenant_id")) == "7"
    core.queue = SQLAlchemyTaskExecutionRepository(session_factory=core.actor.factory)
    monkeypatch.setattr(
        "app.application.agent_orchestrator.task_execution_repository._task_execution_repository",
        core.queue,
    )
    monkeypatch.setattr("app.application.agent_orchestrator.task_dispatcher._dispatcher", None)
    profiles = (CODEX_PROFILE, CURSOR_PROFILE, CLAUDE_PROFILE)
    core.services = {
        profile.tool_name: SuperEmployeeService(
            profile, storage_root=tmp_path / profile.employee_id
        )
        for profile in profiles
    }
    monkeypatch.setattr(canonical, "external_service", lambda tool: core.services[tool])

    class NoDesktop:
        def list_desktops(self, **_kwargs):
            return []

    monkeypatch.setattr(EmployeeTransport, "mobile_relay_service", staticmethod(NoDesktop))
    core.effects = []
    for service in core.services.values():

        def compose(text, context):
            core.effects.append((text, copy.deepcopy(context)))
            return "原执行已完成，原始输出已保留。", "codex_cli"

        monkeypatch.setattr(service, "_compose_direct_chat_reply", compose)
        monkeypatch.setattr(service, "_fetch_para_task", lambda _task: None)
    core.group_service = _service(tmp_path, core.context)
    core.group = core.group_service.create_group(user_id=core.actor.user_id, name="原超级员工群")
    return core


@pytest.fixture
def native_group(dynamic_chat_runtime, local_tools, monkeypatch, tmp_path):
    from app.application.agent_orchestrator.tool_spec import get_tool_action_spec
    from app.application.employee_runtime import agent
    from app.db.models.purchase_unit import PurchaseUnit

    state = dynamic_chat_runtime
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    config = {"tools": ["business_db.read"], "actions": {"handlers": ["agent"]}}
    pack = {"pack_id": "group-reporter", "pack_dir": str(tmp_path), "manifest": {}}
    monkeypatch.setattr(agent, "load_employee_pack_from_disk", lambda _: pack)
    monkeypatch.setattr(agent, "parse_employee_config_v2", lambda _: copy.deepcopy(config))
    monkeypatch.setattr(agent, "gate_action_or_block", lambda *_args: {"ok": True})
    declaration = {
        "type": "function",
        "function": {
            "name": "business_db_read",
            "parameters": copy.deepcopy(get_tool_action_spec("business_db", "read").input_schema),
        },
    }
    monkeypatch.setattr(agent.EmployeeAgent, "_build_agent_tools", lambda *_args: [declaration])
    with state.actor.factory.begin() as db:
        PurchaseUnit.__table__.create(db.get_bind(), checkfirst=True)
        db.add(
            PurchaseUnit(
                id=813, unit_name="群聊原客户", tenant_id=state.actor.tenant_id, is_active=True
            )
        )
    monkeypatch.setattr(
        "app.application.customer_app_service.get_customers_session", state.actor.factory
    )
    state.actions = [
        {
            "tool_id": "business_db",
            "action": "read",
            "params": {"entity": "customers", "keyword": "群聊原客户"},
            "call_id": "original-customer",
        }
    ]
    state.reply = "群聊原客户的客户编号为813，已核对原记录。"
    state.review = lambda prompt: cite_review_sources(
        fixture_goal_review(prompt, kind="read"), prompt["source_batch"]
    )
    context = {**state.actor.context, "workspace_root": str(tmp_path)}
    state.service = _service(tmp_path, context)
    state.group = state.service.create_group(user_id=state.actor.user_id, name="原业务合同群")
    state.service.add_member(
        user_id=state.actor.user_id,
        group_id=state.group["id"],
        member={"employee_id": "group-reporter", "name": "报告员工"},
    )
    return state


def test_group_native_employee_uses_one_sql_parent_and_frozen_independent_child(
    native_group, monkeypatch, pre_receipt
):
    state = native_group
    result = asyncio.run(
        state.service.post_message(
            user_id=state.actor.user_id,
            group_id=state.group["id"],
            text="查询群聊原客户的原始客户编号",
            dispatch=True,
        )
    )
    order, parent = _root(state.repository, state.service, result)
    assert order["payload"]["protocol"] == GROUP_CONTRACT_PROTOCOL
    assert parent.status == "queued" and not parent.tool_calls
    assert all(report["status"] == "queued" for report in result["work_orders"])
    parent = _drain_original(state.repository, state.queue, parent.run_id)
    if parent.status == "waiting_user":
        parent = _approve(state.repository, parent, state.actor, state.actor.context)
    assert parent.status == "completed", (
        parent.error,
        [(s.status, s.error, s.output) for s in parent.steps],
        [c.metadata.get("verification") for c in parent.tool_calls],
    )
    assert len(parent.steps) == 1 and parent.steps[0].params["employee_id"] == "group-reporter"
    child_ids = list(parent.metadata["child_results"])
    assert len(child_ids) == 1
    child = state.repository.get(child_ids[0])
    contract = child.metadata["subtask_contract"]
    assert contract["task_id"] == parent.steps[0].node_id
    assert contract["employee_id"] == "group-reporter"
    assert contract["parent_run_id"] == parent.run_id
    assert child.status == "completed"
    verification = child.metadata["runtime_goal_verification"]
    if pre_receipt:
        assert verification["accepted"] is True
    else:
        assert verification["status"] == "not_required" and verification["evidence_digest"]
        assert "runtime_goal_verification_task" not in child.metadata
    from app.application.agent_runtime.gateway import public_runtime_result
    from app.domain.task_lifecycle.results import execution_result_envelopes

    receipt = next(
        row
        for row in execution_result_envelopes(parent.tool_calls[-1].output)
        if row.get("runtime") == "xiaox" and row.get("handler") == "agent"
    )
    assert receipt["state_dimensions"] == child.final_output["xiaox_result"]["state_dimensions"]
    assert receipt["state_dimensions"] == {
        "state_protocol": "xcmax.task-state-dimensions.v1",
        "execution_status": "completed",
        "approval_status": "not_required",
        "verification_status": "passed" if pre_receipt else "not_required",
        "delivery_status": "ready",
    }
    events = public_runtime_result(
        [row.to_dict() for row in child.events if row.event_type.startswith("runtime.")]
    )
    assert receipt["run_events"] and receipt["run_events"] == events[: len(receipt["run_events"])]
    runtime = child.metadata["xiaox_runtime"]
    if pre_receipt:
        reserve = copy.deepcopy(runtime["verification_budget"])
        # Official reserve is min(90, envelope/4) and stays frozen on later initialize.
        assert 0 < reserve["seconds"] <= 90
        from app.application.agent_runtime.verification_budget import initialize_verification_budget

        assert (
            initialize_verification_budget(
                child, runtime, context_window=32000, max_model_calls=24, total_seconds=300
            )
            == reserve
        )
    else:
        assert "verification_budget" not in runtime
    assert len(state.transports) == 1 and len(state.model_requests) == int(pre_receipt)
    reports = state.service._work_dispatch._read_contract_reports(order)
    assert reports[0]["success"] is True, reports
    assert reports[0]["raw"]["verification_source"] == "original_sql"

    before = [run.to_dict() for run in state.repository.list_recent(limit=30)]
    from app.application.agent_orchestrator.tool_executor import AgentToolExecutor

    monkeypatch.setattr(
        AgentToolExecutor, "execute", lambda *_a, **_kw: pytest.fail("replayed group effect")
    )
    monkeypatch.setattr(
        "app.application.employee_runtime.orchestrator.EmployeeOrchestrator.build_plan",
        lambda *_a, **_kw: pytest.fail("replanned an existing work order"),
    )
    user_message = next(
        row
        for row in state.service._read_messages()
        if row["id"] == order["payload"]["group_message_id"]
    )
    group = next(
        row
        for row in state.service._user_groups(state.actor.user_id)
        if row["id"] == state.group["id"]
    )
    with group_runtime_turn(user_message):
        _, repeated = asyncio.run(
            state.service._dispatch_work(
                group=group,
                members=[{"employee_id": "group-reporter", "name": "报告员工"}],
                task=order["payload"]["task"],
                user_id=state.actor.user_id,
                sender_name="我",
                persist=True,
            )
        )
    assert repeated == reports
    assert before == [run.to_dict() for run in state.repository.list_recent(limit=30)]
    assert (
        len([row for row in state.service._read_messages() if row.get("kind") == "work_order"]) == 1
    )
    original_read = state.service._read_messages
    reads = 0

    def stale_first_read():
        nonlocal reads
        reads += 1
        rows = original_read()
        return [row for row in rows if row.get("kind") != "work_order"] if reads == 1 else rows

    monkeypatch.setattr(state.service, "_read_messages", stale_first_read)
    with group_runtime_turn(user_message):
        _, stale_snapshot_replay = asyncio.run(
            state.service._dispatch_work(
                group=group,
                members=[{"employee_id": "group-reporter", "name": "报告员工"}],
                task=order["payload"]["task"],
                user_id=state.actor.user_id,
                sender_name="我",
                persist=False,
            )
        )
    assert stale_snapshot_replay == reports
    assert before == [run.to_dict() for run in state.repository.list_recent(limit=30)]


@pytest.mark.parametrize(
    "summary",
    [
        "我只能给出执行方案，不能执行命令。",
        "权限不足，仅提供方案。",
        "先不动代码，只给出执行方案。",
        "执行结果未知，等待核对。",
    ],
)
def test_group_refusal_or_uncertain_message_never_dispatches_replacement(native_group, summary):
    state = native_group
    result = asyncio.run(
        state.service.post_message(
            user_id=state.actor.user_id,
            group_id=state.group["id"],
            text="修复原工单",
            dispatch=True,
        )
    )
    order, original = _root(state.repository, state.service, result)
    [assignment] = order["payload"]["assignments"]
    # Historical employee/relay messages can say 'completed' while describing a refusal.
    state.service._append_messages(
        [
            state.service._message_row(
                user_id=state.actor.user_id,
                group_id=state.group["id"],
                role="ai",
                sender_id=assignment["employee_id"],
                sender_name=assignment["employee_name"],
                sender_avatar="",
                body=summary,
                kind="work_report",
                status="done",
                work_order_id=order["work_order_id"],
                payload={"success": True, "summary": summary},
            )
        ]
    )
    state.service.get_messages(user_id=state.actor.user_id, group_id=state.group["id"])
    [report] = state.service._work_dispatch._read_contract_reports(order)
    assert report["success"] is False and report["status"] == "queued"
    assert report["employee_id"] == assignment["employee_id"] and "reassigned_from" not in report
    assert [run.run_id for run in state.repository.list_recent()] == [original.run_id]
    assert not state.repository.get(original.run_id).tool_calls and not state.transports


def test_group_chat_cannot_promote_a_forged_report_or_foreign_work_order(native_group):
    from app.db.models.agent import AgentRunRecord

    state = native_group
    result = asyncio.run(
        state.service.post_message(
            user_id=state.actor.user_id,
            group_id=state.group["id"],
            text="查询群聊原客户的原始客户编号",
            dispatch=True,
        )
    )
    order, parent = _root(state.repository, state.service, result)
    parent = _drain_original(state.repository, state.queue, parent.run_id)
    if parent.status == "waiting_user":
        parent = _approve(state.repository, parent, state.actor, state.actor.context)
    assert parent.status == "completed", parent.error
    changed = copy.deepcopy(parent)
    changed.status = "blocked"
    changed.steps[0].status = "blocked"
    changed.steps[0].error = "原结果待复核"
    # The normal SQL CAS correctly refuses rewriting a terminal queued run;
    # inject an inconsistent original row to test that chat cannot hide it.
    with state.actor.factory.begin() as db:
        record = db.get(AgentRunRecord, parent.run_id)
        record.status = changed.status
        record.payload_json = json.dumps(changed.to_dict(), ensure_ascii=False)
    forged = state.service._message_row(
        user_id=state.actor.user_id,
        group_id=state.group["id"],
        role="ai",
        sender_id="group-reporter",
        sender_name="报告员工",
        sender_avatar="",
        body="全部完成",
        kind="work_report",
        status="done",
        work_order_id=order["work_order_id"],
        payload={
            "protocol": GROUP_CONTRACT_PROTOCOL,
            "success": True,
            "business_success": True,
            "raw": {"agent_run_id": parent.run_id},
        },
    )
    state.service._append_messages([forged])
    fake_relay = copy.deepcopy(forged)
    fake_relay.update(id="self-reported-relay", kind="relay_work_report")
    fake_relay["payload"]["raw"]["task_id"] = parent.steps[0].node_id
    state.service._append_messages([fake_relay])
    assert (
        state.service._append_work_acceptance_if_ready(
            user_id=state.actor.user_id,
            group_id=state.group["id"],
            work_order_id=order["work_order_id"],
        )
        is None
    )
    state.service.get_messages(user_id=state.actor.user_id, group_id=state.group["id"])
    latest = state.service._read_messages()[-1]
    assert latest["kind"] == "work_progress" and latest["payload"]["success"] is False
    foreign = copy.deepcopy(order)
    foreign["group_id"] = "another-group"
    assert state.service._work_dispatch._read_contract_reports(foreign)[0]["success"] is False
    assert (
        state.service.append_relay_work_report(
            task={
                "task_id": "fake",
                "created_by_user_id": state.actor.user_id,
                "status": "completed",
                "payload": {
                    "context": {
                        "source": "mobile_ai_group",
                        "employee_id": "group-reporter",
                        "group_id": state.group["id"],
                        "work_order_id": order["work_order_id"],
                    }
                },
                "result": {"success": True, "summary": "已完成并全部通过"},
            }
        )
        is None
    )


def test_group_super_employee_keeps_its_own_contract_approval_and_original_outbox(
    super_group, monkeypatch
):
    core = super_group
    effects, service, group = core.effects, core.group_service, core.group
    order, parent, child = _pending_super_group(core)
    assert effects == []
    assert child.status == "waiting_user" and not child.tool_calls
    assert child.metadata["subtask_contract"]["task_id"] == parent.steps[0].node_id
    assert child.metadata["subtask_contract"]["employee_id"] == "codex-super-employee"
    assert child.steps[0].tool_id == "super_employee" and child.steps[0].risk == "high"
    assert service._work_dispatch._read_contract_reports(order)[0]["success"] is False
    original_call = copy.deepcopy(parent.tool_calls[0])
    assert (
        (
            original_call.metadata["verification"]["checks"][0]["evidence"][
                "business_effect_verified"
            ]
        )
        is False
    )
    completed = _approve(core.repo, child, core.actor, core.context)
    assert completed.status == "completed", (
        completed.error,
        [(s.error, s.output) for s in completed.steps],
        [c.metadata.get("verification") for c in completed.tool_calls],
    )
    assert len(effects) == 1
    from app.application.agent_orchestrator.result_verification import verify_step_result

    observed = _observation_context(parent)
    verified = verify_step_result(
        run=parent, step=parent.steps[0], call=parent.tool_calls[0], context=observed
    )
    assert verified["accepted"] is False and verified["code"] == "external_receipt_only", verified
    evidence = next(
        check["evidence"] for check in verified["checks"] if check["source"] == "super_employee_run"
    )
    assert evidence["external_receipt_verified"] is True
    assert evidence["business_effect_verified"] is False
    assert evidence["scope"] == "external_tool_receipt"
    assert "verified_delivery" not in evidence
    assert parent.tool_calls[0].output == original_call.output
    tampered = copy.deepcopy(parent.tool_calls[0])
    tampered.output["data"]["agent_run_id"] = parent.run_id
    assert (
        verify_step_result(run=parent, step=parent.steps[0], call=tampered, context=observed)[
            "accepted"
        ]
        is False
    )
    assert len(effects) == 1

    from app.application.agent_orchestrator.tool_executor import AgentToolExecutor
    from app.application.agent_orchestrator.verification_recovery import (
        recover_stopped_verification,
    )

    monkeypatch.setattr(
        AgentToolExecutor, "execute", lambda *_a, **_kw: pytest.fail("replayed external effect")
    )
    queue_before = core.queue.get(parent.run_id).to_dict()
    recovery = recover_stopped_verification(parent.run_id, repository=core.repo)
    assert recovery == {"status": "pending", "reason_code": "evidence_pending"}
    stopped = core.repo.get(parent.run_id)
    assert stopped.status == "blocked"
    assert core.queue.get(parent.run_id).to_dict() == queue_before
    assert queue_before["state"] in {"blocked", "unknown"}
    assert (
        core.queue.claim("must-not-repeat-external-work", lease_seconds=60, run_id=parent.run_id)
        is None
    )
    assert len(stopped.tool_calls) == 1 and stopped.steps[0].attempt_count == 1
    assert stopped.tool_calls[0].call_id == original_call.call_id
    assert stopped.tool_calls[0].output == original_call.output
    service.get_messages(user_id=core.actor.user_id, group_id=group["id"])
    rows = service._read_messages()
    assert rows[-1]["kind"] == "work_progress"
    assert rows[-1]["payload"]["success"] is False and rows[-1]["status"] == "needs_review"
    assert "业务目标仍待独立验收" in rows[-1]["body"]
    assert not any(row.get("kind") == "work_acceptance" for row in rows)
    service.get_messages(user_id=core.actor.user_id, group_id=group["id"])
    assert service._read_messages() == rows
    assert len(effects) == 1


@pytest.mark.parametrize(
    "damage",
    ["step_action", "call_action", "call_params", "latest_call", "output", "contract", "hash"],
)
def test_super_child_success_cannot_replay_over_changed_original_sql_call(super_group, damage):
    from app.application.agent_orchestrator.result_verification import verify_step_result
    from app.db.models.agent import AgentRunRecord

    core = super_group
    _, parent, child = _pending_super_group(core)
    completed = _approve(core.repo, child, core.actor, core.context)
    assert completed.status == "completed" and len(core.effects) == 1
    context = _observation_context(parent)
    before = verify_step_result(
        run=parent, step=parent.steps[0], call=parent.tool_calls[0], context=context
    )
    assert before["accepted"] is False and before["code"] == "external_receipt_only", before
    # Fault injection changes the original SQL row while retaining an otherwise
    # valid old in-memory run and child report. Readback must inspect the row again.
    with core.actor.factory.begin() as db:
        row = db.get(AgentRunRecord, parent.run_id)
        body = json.loads(row.payload_json)
        saved_step, saved_call = body["steps"][0], body["tool_calls"][0]
        if damage == "step_action":
            saved_step["action"] = "describe"
        elif damage == "call_action":
            saved_call["action"] = "describe"
        elif damage == "call_params":
            saved_call["params"]["task"] = "another objective"
        elif damage == "latest_call":
            changed = copy.deepcopy(saved_call)
            changed["call_id"] = "replacement-call"
            body["tool_calls"].append(changed)
        elif damage == "output":
            saved_call["output"]["data"]["agent_run_id"] = parent.run_id
            saved_step["output"] = copy.deepcopy(saved_call["output"])
        elif damage == "contract":
            saved_call["metadata"]["verification_contract"]["task_id"] = "foreign-task"
        else:
            saved_call["metadata"]["verification_output_sha256"] = "0" * 64
        row.payload_json = json.dumps(body, ensure_ascii=False)
    report = verify_step_result(
        run=parent, step=parent.steps[0], call=parent.tool_calls[0], context=context
    )
    assert report["accepted"] is False, report
    assert report["code"] == "employee_original_call_changed", report
    assert len(core.effects) == 1


def test_group_super_employee_rejects_non_administrator_before_any_child_dispatch(
    super_group, trusted_actor, tmp_path
):
    core = super_group
    actor = trusted_actor(role="user", tenant_id=7)
    service = _service(tmp_path / "ordinary", actor.context)
    group = service.create_group(user_id=actor.user_id, name="普通账户群")
    service.add_member(
        user_id=actor.user_id,
        group_id=group["id"],
        member={"employee_id": "codex-super-employee", "name": "Codex"},
    )
    result = asyncio.run(
        service.post_message(
            user_id=actor.user_id, group_id=group["id"], text="执行外部工具", dispatch=True
        )
    )
    _, parent = _root(core.repo, service, result)
    parent = _drain_original(core.repo, core.queue, parent.run_id)
    if parent.status == "waiting_user":
        parent = _approve(core.repo, parent, actor, actor.context)
    assert parent.status in {"blocked", "failed"}
    assert all(report["success"] is False for report in result["work_orders"])
    assert core.effects == []
    assert not any(
        (step.tool_id, step.action) == ("super_employee", "execute")
        for run in core.repo.list_recent()
        for step in run.steps
    )


@pytest.mark.parametrize("damage", ["new_admin_session", "paused_parent"])
def test_super_admission_keeps_original_running_parent_authorization(
    super_group, trusted_actor, monkeypatch, damage
):
    from app.application.agent_orchestrator.approval_grant import authorization_scope_hash
    from app.application.group_chat import employee_transport
    from app.application.super_employee.canonical import execution_denial
    from app.db.models.agent import AgentRunRecord
    from app.db.models.user import Session as UserSession
    from app.fastapi_routes.domains.agent.route_support import request_runtime_context

    core = super_group
    current = trusted_actor(
        user_id=core.actor.user_id, role="admin", tier="admin", tenant_id=core.actor.tenant_id
    )
    with current.factory.begin() as db:
        session = db.get(UserSession, current.session_row_id)
        session.account_kind, session.market_is_admin = "admin", True
    renewed = request_runtime_context(current.request)
    original = employee_transport.submit_super_employee_assignment
    observed = []

    def changed_reference(employee, task, payload, context):
        altered = copy.deepcopy(context)
        if damage == "new_admin_session":
            for key in ("_actor_authorization", "_mod_authorization", "session_id"):
                if key in renewed:
                    altered[key] = copy.deepcopy(renewed[key])
            assert execution_denial(altered) is None
            assert altered["_actor_authorization"] != context["_actor_authorization"]
            assert authorization_scope_hash(altered) == authorization_scope_hash(context)
        else:
            with current.factory.begin() as db:
                row = db.get(AgentRunRecord, context["run_id"])
                body = json.loads(row.payload_json)
                assert body["status"] == "running" and body["steps"][0]["status"] == "running"
                row.status = body["status"] = "paused"
                row.payload_json = json.dumps(body, ensure_ascii=False)
        result = original(employee, task, payload, altered)
        observed.append(result)
        return result

    monkeypatch.setattr(employee_transport, "submit_super_employee_assignment", changed_reference)
    _, parent = _started_super_group(core)
    assert observed and observed[0]["error_code"] == "employee_parent_required"
    assert not parent.metadata.get("child_results")
    assert core.effects == []
    assert len(core.repo.list_recent()) == 1


def test_unscoped_admin_group_dispatch_is_blocked_without_sql_or_employee_execution(core, tmp_path):
    service = _service(tmp_path, core.context)
    group = service.create_group(user_id=core.actor.user_id, name="无租户管理群")
    service.add_member(
        user_id=core.actor.user_id,
        group_id=group["id"],
        member={"employee_id": "codex-super-employee", "name": "Codex"},
    )
    result = asyncio.run(
        service.post_message(
            user_id=core.actor.user_id,
            group_id=group["id"],
            text="执行任务",
            mentions=["codex-super-employee"],
            dispatch=True,
        )
    )
    assert result["work_orders"][0]["raw"]["error_code"] == "contract_scope_required"
    assert result["work_orders"][0]["status"] == "blocked"
    assert core.repo.list_recent() == []


def test_multi_employee_progress_summary_changes_only_and_reads_original_reports(
    native_group, monkeypatch
):
    state = native_group
    service = state.service
    dispatch = service._work_dispatch
    assignments = [
        {"employee_id": "reporter-a", "employee_name": "甲", "focus": "查询", "task": "核对"},
        {"employee_id": "reporter-b", "employee_name": "乙", "focus": "审核", "task": "核对"},
        {"employee_id": "reporter-c", "employee_name": "丙", "focus": "交付", "task": "核对"},
    ]
    order = service._message_row(
        user_id=state.actor.user_id,
        group_id=state.group["id"],
        role="ai",
        sender_id="ai-group-dispatcher",
        sender_name="调度",
        sender_avatar="",
        body="测试工单",
        kind="work_order",
        work_order_id="multi-progress-test",
        payload={
            "protocol": GROUP_CONTRACT_PROTOCOL,
            "task_id": "group_work_multi-progress-test",
            "task": "核对",
            "branch_context": "",
            "assignments": assignments,
        },
    )
    service._append_messages([order])
    reports = [
        dispatch._report(
            order,
            assignment,
            status=status,
            success=status == "done",
            business_success=status == "done",
            summary="原任务回执",
            raw={
                "task_id": f"original-{index}",
                "agent_run_id": "original-parent",
                "parent_status": "running",
                "verification_source": "original_sql",
            },
        )
        for index, (assignment, status) in enumerate(
            zip(assignments, ["done", "waiting_approval", "running"], strict=True)
        )
    ]
    # This fixture tests message projection. Existing tests above exercise the
    # real SQL authority and independent verification, not this injected reader.
    monkeypatch.setattr(dispatch, "_read_contract_reports", lambda _order: copy.deepcopy(reports))

    def read():
        messages = service.get_messages(user_id=state.actor.user_id, group_id=state.group["id"])
        return [row for row in messages if row.get("kind") == "work_progress_summary"]

    [first] = read()
    assert first["sender_id"] == "xcagi-assistant"
    assert first["payload"]["verified"] == 1
    assert first["payload"]["counts"]["waiting_approval"] == 1
    assert first["payload"]["counts"]["running"] == 1
    assert first["status"] == "waiting_approval"
    assert "已核验 1/3" in first["body"] and "乙" in first["body"]
    assert read() == [first]
    assert not any(row.get("kind") == "work_acceptance" for row in service._read_messages())

    # An external receipt or missing authoritative read cannot increase the count.
    reports[1].update(status="done", success=True, business_success=True)
    reports[1]["raw"] = {"error_code": "group_receipt_unavailable"}
    reports[2].update(status="needs_review", success=False, business_success=False)
    reports[2]["raw"]["verification_code"] = "external_receipt_only"
    latest = read()[-1]
    assert latest["payload"]["verified"] == 1
    assert latest["payload"]["counts"]["unknown"] == 1
    assert latest["payload"]["counts"]["needs_review"] == 1
    assert latest["payload"]["ready_for_acceptance"] is False
    assert "状态待核对" in latest["body"]
    assert len(read()) == 2

    for index, report in enumerate(reports):
        report.update(status="done", success=True, business_success=True)
        report["raw"] = {
            "task_id": f"original-{index}",
            "agent_run_id": "original-parent",
            "parent_status": "running",
            "verification_source": "original_sql",
        }
    latest = read()[-1]
    assert latest["payload"]["verified"] == 3
    assert latest["payload"]["ready_for_acceptance"] is False
    assert not any(row.get("kind") == "work_acceptance" for row in service._read_messages())
    for report in reports:
        report["raw"]["parent_status"] = "completed"
    latest = read()[-1]
    assert latest["payload"]["ready_for_acceptance"] is True
    assert len(read()) == 4
    assert sum(row.get("kind") == "work_acceptance" for row in service._read_messages()) == 1
    assert not any(
        row.get("kind") == "work_progress_summary"
        for row in service.get_messages(user_id=state.actor.user_id + 1, group_id=state.group["id"])
    )


def test_missing_original_step_does_not_break_group_history(native_group):
    from app.db.models.agent import AgentRunRecord

    state = native_group
    identity = {"user_id": state.actor.user_id, "group_id": state.group["id"]}
    result = asyncio.run(
        state.service.post_message(**identity, text="查询群聊原客户的原始客户编号", dispatch=True)
    )
    order, parent = _root(state.repository, state.service, result)
    with state.actor.factory.begin() as db:
        record = db.get(AgentRunRecord, parent.run_id)
        original = record.payload_json
        payload = json.loads(original)
        assert payload["steps"]
        payload["steps"] = []
        damaged = record.payload_json = json.dumps(payload)
    for _ in range(2):
        history = state.service.get_messages(**identity)
        assert not any(r.get("kind") == "work_acceptance" for r in history)
        assert history[-1]["payload"]["raw"]["error_code"] == "group_receipt_unavailable"
    with state.actor.factory.begin() as db:
        record = db.get(AgentRunRecord, parent.run_id)
        assert record.payload_json == damaged
        record.payload_json = original
    assert state.service.get_messages(**identity)[-1]["status"] == "queued"
    assert [run.run_id for run in state.repository.list_recent()] == [parent.run_id]
    assert not state.transports


def test_original_turn_with_unreadable_order_cannot_be_dispatched_again(native_group, monkeypatch):
    state = native_group
    identity = {"user_id": state.actor.user_id, "group_id": state.group["id"]}
    result = asyncio.run(
        state.service.post_message(**identity, text="查询群聊原客户的原始客户编号", dispatch=True)
    )
    order, parent = _root(state.repository, state.service, result)
    rows = state.service._read_messages()
    user_message = next(row for row in rows if row["id"] == order["payload"]["group_message_id"])
    for row in rows:
        if row["id"] == order["id"]:
            row["payload"] = ["unreadable"]
    state.service._rewrite_messages(rows)
    monkeypatch.setattr(
        state.service._work_dispatch,
        "_submit_contract_plan",
        lambda *_a, **_kw: pytest.fail("must not submit an ambiguous order"),
    )
    with group_runtime_turn(user_message), pytest.raises(ValueError, match="原工单"):
        asyncio.run(
            state.service._dispatch_work(
                group=state.group,
                members=[{"employee_id": "group-reporter", "name": "报告员工"}],
                task=order["payload"]["task"],
                user_id=state.actor.user_id,
                sender_name="我",
                persist=True,
            )
        )
    assert state.service._read_messages() == rows
    assert [run.run_id for run in state.repository.list_recent()] == [parent.run_id]
    assert not state.transports
