"""Read back the original team task across polling rounds and service restarts."""

from types import SimpleNamespace

import pytest

from app.application.ai_group_chat_service import AiGroupChatService
from tests.test_application.test_ai_group_chat_service import (
    _shared_setup_acceptance_0,
    make_service,
)


@pytest.mark.parametrize(
    "prior",
    ["running", "missing", "legacy", "partial", "unconfirmed", "awaiting_parent", "reconcile"],
)
@pytest.mark.parametrize(
    "final", ["completed", "failed", "merge_conflict", "cancelled", "canceled"]
)
def test_partial_result_does_not_claim_final_report(tmp_path, monkeypatch, prior, final):
    task_id = "original-task"
    employee = "codex-super-employee"
    result = {
        "task_id": task_id,
        "role": "assistant",
        "kind": "codex_result",
        "body": "子任务已返回",
        "status": "completed",
        "task_status": "running",
    }
    if prior == "missing":
        result.pop("task_status")
        result.pop("status")
    dispatcher = {"task_id": task_id, "kind": "dispatcher", "task_status": "running"}
    if prior == "partial":
        result.update(task_status="", subtask_id="child")
    if prior in {"unconfirmed", "awaiting_parent", "reconcile"}:
        result.update(task_status="completed")
        if prior == "reconcile":
            dispatcher.update(task_status="completed", reconciliation_required=True)
        if prior == "unconfirmed":
            dispatcher.update(task_status="completed", status="dispatch_unknown")
    reads = []

    def list_messages(*, user_id, limit):
        reads.append(user_id)
        if prior in {"unconfirmed", "awaiting_parent", "reconcile"}:
            return [dict(dispatcher), dict(result)]
        return [dict(result)]

    monkeypatch.setattr(
        AiGroupChatService, "_mobile_relay_service", staticmethod(lambda: SimpleNamespace())
    )
    monkeypatch.setattr(
        AiGroupChatService,
        "_super_employee_service",
        staticmethod(lambda _: SimpleNamespace(list_messages=list_messages)),
    )
    svc = make_service(tmp_path)
    group = svc.create_group(user_id=1, name="协作")
    identity = {"user_id": 1, "group_id": group["id"]}
    svc.add_member(**identity, member={"employee_id": employee, "name": "组员"})
    _shared_setup_acceptance_0(svc, "order-1", group, "已接单", "汇总", "汇总", task_id)
    if prior == "legacy":
        svc._append_messages(
            [
                svc._message_row(
                    **identity,
                    role="ai",
                    sender_id=employee,
                    sender_name="组员",
                    sender_avatar="",
                    body="旧进度",
                    kind="relay_work_report",
                    status="running",
                    work_order_id="order-1",
                    payload={"raw": {"task_id": task_id}, "status": "running"},
                )
            ]
        )
    messages = svc.get_messages(**identity)
    assert not any(m["kind"] == "work_acceptance" for m in messages)
    assert sum(m["kind"] == "relay_work_report" for m in messages) == int(prior == "legacy")
    if prior == "running":
        assert any(m["kind"] == "work_progress" for m in messages)

    result.update(task_status=final, status=final, body="共三条记录")
    dispatcher.update(task_status=final, status=final, reconciliation_required=False)
    expected = {"merge_conflict": "blocked", "canceled": "cancelled"}.get(final, final)
    restarted = make_service(tmp_path)
    restarted.get_messages(**identity)
    history = restarted.get_messages(**identity)
    [report] = [m for m in history if m["kind"] == "relay_work_report" and m["status"] == expected]
    assert "共三条记录" in report["body"]
    [acceptance] = [m for m in history if m["kind"] == "work_acceptance"]
    assert acceptance["status"] == ("completed" if final == "completed" else "needs_review")
    assert reads == [1, 1]
