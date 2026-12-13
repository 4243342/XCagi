"""Original group receipts remain observable after the employee's chat page rolls over."""

from types import SimpleNamespace

import pytest

from app.application.ai_group_chat_service import AiGroupChatService
from app.application.codex_super_employee_service import CodexSuperEmployeeService
from app.application.message_repository import MessageRepository
from app.infrastructure.persistence.super_employee_history_index import HistoryIndexUnavailable
from tests.test_application.test_ai_group_chat_service import (
    _shared_setup_acceptance_0,
    make_service,
)


@pytest.mark.parametrize("indexed", [True, False])
@pytest.mark.parametrize("state", ["old", "split", "flag", "recent", "mismatch", "noise"])
def test_original_receipt_outside_visible_page(tmp_path, monkeypatch, state, indexed):
    service = make_service(tmp_path)
    group = service.create_group(user_id=1, name="汇总")
    identity = {"user_id": 1, "group_id": group["id"]}
    _shared_setup_acceptance_0(service, "order", group, "已接单", "汇总", "汇总", "original")
    employee = CodexSuperEmployeeService(storage_root=tmp_path)
    dispatch = {
        "role": "system",
        "user_id": 1,
        "task_id": "original",
        "kind": "dispatcher",
        "status": "dispatch_unknown" if state == "split" else "completed",
        "task_status": "completed",
        "reconciliation_required": state == "flag",
        "body": "回报已到",
    }
    result = {
        "role": "assistant",
        "user_id": 1,
        "task_id": "original",
        "kind": "codex_result",
        "status": "completed",
        "task_status": "completed",
        "body": "共三条记录",
    }
    filler = [{"user_id": 1, "role": "assistant", "body": str(i)} for i in range(230)]
    rows = {
        "old": [dispatch, result, *filler],
        "split": [dispatch, *filler, result],
        "flag": [*filler, dispatch, result],
        "recent": [*filler, dispatch, result],
        "mismatch": [
            dict(dispatch, dispatch_request_id="first"),
            *filler,
            dict(result, dispatch_request_id="other"),
        ],
        "noise": [dispatch, result, *filler, dict(result, kind="note", body="备注")],
    }[state]
    employee._append_messages([*rows, dict(result, user_id=2, body="其他人")])
    if not indexed:

        def unavailable(*args, **kwargs):
            raise HistoryIndexUnavailable

        monkeypatch.setattr(employee._messages.history_index, "read", unavailable)
    monkeypatch.setattr(employee, "_fetch_para_task", lambda *_: pytest.fail("unexpected fetch"))
    monkeypatch.setattr(AiGroupChatService, "_mobile_relay_service", staticmethod(SimpleNamespace))
    monkeypatch.setattr(
        AiGroupChatService, "_super_employee_service", staticmethod(lambda _: employee)
    )
    decoded = []
    decode = MessageRepository.decode_line

    def track(data, cipher):
        row = decode(data, cipher)
        if row:
            decoded.append(row["user_id"])
        return row

    monkeypatch.setattr(MessageRepository, "decode_line", staticmethod(track))
    history = service.get_messages(**identity)
    if state in {"split", "flag", "mismatch"}:
        assert not any(m["kind"] in {"relay_work_report", "work_acceptance"} for m in history)
    else:
        [receipt] = [m for m in history if m["kind"] == "work_acceptance"]
        assert receipt["status"] == "completed"
        [report] = [m for m in history if m["kind"] == "relay_work_report"]
        assert "共三条记录" in report["body"] and "其他人" not in report["body"]
    if indexed:
        assert 0 < len(decoded) <= 4 and set(decoded) == {1}
    page = employee.list_messages(user_id=1, limit=500)
    assert len(page) == 200
    assert all("reconciliation_required" not in row for row in page)
    if state == "old":
        assert not any(m["task_id"] == "original" for m in page)


@pytest.mark.parametrize("indexed", [True, False])
def test_group_rechecks_inconsistent_child_before_accepting(tmp_path, monkeypatch, indexed):
    service = make_service(tmp_path)
    group = service.create_group(user_id=1, name="任务回读")
    identity = {"user_id": 1, "group_id": group["id"]}
    _shared_setup_acceptance_0(service, "order", group, "已接单", "汇总", "汇总", "original")
    employee = CodexSuperEmployeeService(storage_root=tmp_path)
    employee._append_messages(
        [
            {
                "role": "system",
                "user_id": 1,
                "task_id": "original",
                "kind": "dispatcher",
                "status": "running",
                "body": "正在汇总",
            }
        ]
    )
    observations = []

    def observe(task):
        observations.append(task)
        first = len(observations) == 1
        return {
            "id": task,
            "status": " COMPLETED ",
            "subTasks": [
                {
                    "id": "entry",
                    "task_id": "other" if first else task,
                    "status": " Completed ",
                    "logs": [{"content": "不相关结果" if first else "三条记录已汇总"}],
                }
            ],
        }

    def source(_):
        reader = CodexSuperEmployeeService(storage_root=tmp_path)
        monkeypatch.setattr(reader, "_fetch_para_task", observe)
        if not indexed:

            def unavailable(*args):
                raise HistoryIndexUnavailable

            monkeypatch.setattr(reader._messages.history_index, "read", unavailable)
        return reader

    monkeypatch.setattr(AiGroupChatService, "_mobile_relay_service", staticmethod(SimpleNamespace))
    monkeypatch.setattr(AiGroupChatService, "_super_employee_service", staticmethod(source))
    initial = service.get_messages(**identity)
    assert not any(m["kind"] in {"relay_work_report", "work_acceptance"} for m in initial)
    for _ in range(2):
        page = make_service(tmp_path).get_messages(**identity)
        [receipt] = [m for m in page if m["kind"] == "work_acceptance"]
        assert receipt["status"] == "completed"
        [report] = [m for m in page if m["kind"] == "relay_work_report"]
        assert "三条记录已汇总" in report["body"]
    assert observations == ["original", "original"]
    assert all("不相关结果" not in m["body"] for m in employee._read_all_message_rows())
