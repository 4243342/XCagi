"""Group history reflects original task controls without sending work again."""

import asyncio
import json

import pytest

from app.application.agent_orchestrator.orchestrator import AgentOrchestrator
from app.application.group_chat.message_formatting import ChatFormatting
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_http_runtime import dynamic_chat_runtime as dynamic_chat_runtime
from tests.fixtures.xiaox_http_runtime import runtime_entry as runtime_entry
from tests.test_application.test_ai_group_chat_service import make_service
from tests.test_application.test_group_chat_concurrent_refresh import _order, _reports
from tests.test_application.test_subtask_contract_group_dispatch import _root
from tests.test_application.test_subtask_contract_group_dispatch import native_group as native_group


@pytest.mark.parametrize(
    "action,status,label",
    [
        ("pause", "paused", "已暂停"),
        ("cancel", "cancelled", "已取消"),
        ("pause_uncertain", "unknown", "核对"),
        ("cancel_uncertain", "unknown", "核对"),
        ("decision", "waiting_input", "补充信息"),
        ("step_auth", "waiting_auth", "等待授权"),
        ("step_input", "waiting_input", "补充信息"),
        ("authorization", "waiting_auth", "等待授权"),
    ],
)
def test_original_control_replaces_queued_group_progress(native_group, action, status, label):
    from app.db.models.agent import AgentRunRecord

    state = native_group
    identity = {"user_id": state.actor.user_id, "group_id": state.group["id"]}
    result = asyncio.run(
        state.service.post_message(**identity, text="查询群聊原客户的原始客户编号", dispatch=True)
    )
    order, parent = _root(state.repository, state.service, result)
    controller = AgentOrchestrator(repository=state.repository)
    if action.endswith("_uncertain"):
        with state.actor.factory.begin() as db:
            record = db.get(AgentRunRecord, parent.run_id)
            data = json.loads(record.payload_json)
            data["metadata"]["recovery"] = {"state": "manual_reconciliation_required"}
            record.payload_json = json.dumps(data)
    if action.startswith(("pause", "cancel")):
        control = controller.pause_run if action.startswith("pause") else controller.cancel_run
        expected = "paused" if action.startswith("pause") else "cancelled"
        assert control(parent.run_id, requested_by=parent.user_id).status == expected
    else:
        with state.actor.factory.begin() as db:
            record = db.get(AgentRunRecord, parent.run_id)
            data = json.loads(record.payload_json)
            record.status = data["status"] = status if action == "authorization" else "waiting_user"
            data["steps"][0]["status"] = "waiting_user"
            if action == "step_auth":
                data["steps"][0]["output"] = {"requires_token": True}
            elif action == "step_input":
                data["steps"][0]["output"] = {"needs_user_input": True}
            elif action == "decision":
                data["steps"][0]["output"] = {
                    "requires_user_decision": True,
                    "question": "核对哪一项？",
                }
            record.payload_json = json.dumps(data)

    before = state.repository.get(parent.run_id).to_dict()
    for _ in range(2):
        rows = state.service.get_messages(**identity)
        latest = [r for r in rows if r.get("work_order_id") == order["work_order_id"]][-1]
        assert latest["status"] == status
        assert label in latest["body"]
        assert "重试、改派" not in latest["body"]
        assert not any(row.get("kind") == "work_acceptance" for row in rows)
    assert state.repository.get(parent.run_id).to_dict() == before
    if action == "pause":
        resumed = controller.resume_run(
            parent.run_id,
            requested_by=parent.user_id,
            runtime_context=state.actor.context,
            execution_queue=state.queue,
        )
        assert resumed.status == "queued"
        latest = state.service.get_messages(**identity)[-1]
        assert latest["status"] == "queued"
        assert latest["payload"]["raw"]["agent_run_id"] == parent.run_id
        assert state.queue.get(parent.run_id).execution_count == 0
    assert not state.transports and not state.model_requests


@pytest.mark.parametrize(
    "state,label",
    [
        ("paused", "已暂停"),
        ("waiting_auth", "等待授权"),
        ("retrying", "重试"),
        ("running", "执行中"),
        ("cancelled", "已取消"),
        ("blocked", "阻塞"),
    ],
)
def test_employee_status_does_not_invite_duplicate_dispatch(state, label):
    body = ChatFormatting.format_work_report_message(
        {"name": "甲"}, {"status": state, "success": False}
    )
    assert label in body
    assert "状态：失败" not in body and "重试、改派" not in body
    assert label in ChatFormatting.public_status_label(state)


@pytest.mark.parametrize("state,label", [("paused", "暂停"), ("waiting_auth", "授权")])
def test_multi_employee_summary_preserves_unfinished_action(tmp_path, monkeypatch, state, label):
    service = make_service(tmp_path)
    identity = _order(service, "核对")

    def read(order):
        reports = _reports(order)
        for report in reports:
            report["raw"]["parent_status"] = state
        reports[1].update(status=state, success=False, business_success=False, summary=label)
        return reports

    monkeypatch.setattr(service._work_dispatch, "_read_contract_reports", read)
    for _ in range(2):
        rows = service.get_messages(**identity)
        [summary] = [r for r in rows if r.get("kind") == "work_progress_summary"]
        assert summary["status"] == state
        assert label in summary["payload"]["next_step"]
        assert summary["payload"]["verified"] == 1
        assert not summary["payload"]["ready_for_acceptance"]
        assert not any(r.get("kind") == "work_acceptance" for r in rows)
