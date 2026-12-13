"""A failed observation must not displace or settle another original task."""

from collections import Counter

import pytest

from app.application.codex_super_employee_service import CodexSuperEmployeeService
from app.infrastructure.persistence.super_employee_history_index import HistoryIndexUnavailable


def _dispatch(task):
    return {
        "user_id": 1,
        "task_id": task,
        "dispatch_request_id": "request-" + task,
        "role": "system",
        "kind": "dispatcher",
        "status": "running",
        "dispatcher": "para_api",
        "body": "original " + task,
    }


def _completed(task):
    return {
        "id": task,
        "status": "completed",
        "subtasks": [{"id": "sub", "status": "completed", "title": "result " + task}],
    }


@pytest.mark.parametrize("indexed", [True, False])
@pytest.mark.parametrize(
    "fault",
    [
        "timeout",
        "foreign",
        "missing",
        "conflict",
        "malformed",
        "no_state",
        "blank_state",
        "invalid_state",
        "invalid_children",
        "foreign_child",
        "malformed_child",
        "invalid_child_state",
    ],
)
def test_fault_isolated_and_only_original_observation_retried(
    tmp_path, monkeypatch, indexed, fault
):
    service = CodexSuperEmployeeService(storage_root=tmp_path)
    service._append_messages([_dispatch("first"), _dispatch("second")])
    observations = []

    def fetch(task):
        observations.append(task)
        reply = _completed(task)
        if task == "first" and observations.count(task) == 1:
            if fault == "timeout":
                raise TimeoutError("observation unavailable")
            if fault == "foreign":
                return _completed("wrong")
            if fault == "conflict":
                return dict(reply, task_id="wrong")
            if fault == "missing":
                reply.pop("id")
            if fault == "no_state":
                reply.pop("status")
            if fault == "blank_state":
                reply["status"] = "  "
            if fault == "invalid_state":
                reply["status"] = ["completed"]
            if fault == "invalid_children":
                reply["subtasks"] = {"status": "completed"}
            if fault == "foreign_child":
                reply["subtasks"][0]["task_id"] = "second"
            if fault == "malformed_child":
                reply["subTasks"] = [None]
            if fault == "invalid_child_state":
                reply["subtasks"][0]["status"] = ["failed"]
            if fault == "malformed":
                return ["invalid"]
        return reply

    def restore():
        reader = CodexSuperEmployeeService(storage_root=tmp_path)
        monkeypatch.setattr(reader, "_fetch_para_task", fetch)
        if not indexed:

            def unavailable(*args):
                raise HistoryIndexUnavailable

            monkeypatch.setattr(reader._messages.history_index, "read", unavailable)
        return reader.group_task_messages(user_id=1, task_ids={"first", "second"})

    page = restore()
    [pending] = [m for m in page if m["task_id"] == "first"]
    assert pending["status"] == "running" and pending["body"] == "original first"
    assert any("result second" in m["body"] for m in page)
    assert Counter(observations) == {"first": 1, "second": 1}
    assert len(restore()) == 4
    restore()
    assert Counter(observations) == {"first": 2, "second": 1}
    results = [m for m in service._read_all_message_rows() if m["kind"] == "codex_result"]
    assert sorted((m["task_id"], m["dispatch_request_id"]) for m in results) == [
        ("first", "request-first"),
        ("second", "request-second"),
    ]


@pytest.mark.parametrize("progress", [float("inf"), float("nan"), 10**400, -1, 101, True])
def test_invalid_progress_does_not_block_valid_sibling(tmp_path, monkeypatch, progress):
    service = CodexSuperEmployeeService(storage_root=tmp_path)
    service._append_messages([_dispatch("first"), _dispatch("second")])

    def fetch(task):
        if task == "first":
            return {
                "task_id": task,
                "status": "running",
                "subtasks": [{"progress": progress}, {"progress": 60}],
            }
        return _completed(task)

    monkeypatch.setattr(service, "_fetch_para_task", fetch)
    page = service.list_messages(user_id=1)
    [first] = [m for m in page if m["task_id"] == "first"]
    assert "进度 60%" in first["body"]
    assert any("result second" in m["body"] for m in page)


@pytest.mark.parametrize("fault", ["timeout", "conflict", "wrong", "missing", "child", "state"])
def test_readback_keeps_original_receipt_until_a_matching_observation(tmp_path, monkeypatch, fault):
    from pathlib import Path

    from tests.test_application.test_super_employee_dispatch_recovery import _ack, _service

    create, requests = _service(tmp_path, monkeypatch, _ack, task_status="completed")
    first = create()._invoke_native(
        user_id=7, message="汇总测试结果", context={"request_id": "batch-readback", "mode": "code"}
    )
    outbox = Path(first["dispatch"]["outbox_path"])
    original = outbox.read_bytes()
    before = len(requests)
    identity = {"user_id": 7, "request_id": "batch-readback", "task_id": "task-original"}
    reader = create()

    def fetch(task):
        if fault == "timeout":
            raise TimeoutError("unavailable")
        if fault == "wrong":
            return _completed("other")
        if fault == "missing":
            return {"status": "completed"}
        if fault == "child":
            reply = _completed(task)
            reply["subtasks"][0]["task_id"] = "other"
            return reply
        if fault == "state":
            return dict(_completed(task), status=None)
        return dict(_completed(task), task_id="other")

    monkeypatch.setattr(reader, "_fetch_para_task", fetch)
    assert reader.read_dispatch_receipt(**identity) is None
    assert outbox.read_bytes() == original
    restored = create().read_dispatch_receipt(**identity)
    assert restored["dispatch"]["status"] == "completed"
    assert requests[before:] == [("GET", "para.test", "/api/tasks/task-original")]
    assert outbox.read_bytes() == original


@pytest.mark.parametrize("indexed", [True, False])
@pytest.mark.parametrize("state", ["cancelled", "canceled", " CANCELED ", "CANCELLED"])
def test_cancelled_without_child_receipts_stops_polling(tmp_path, monkeypatch, indexed, state):
    service = CodexSuperEmployeeService(storage_root=tmp_path)
    service._append_messages([_dispatch("stopped"), _dispatch("second")])
    observations = []

    def fetch(task):
        observations.append(task)
        if task == "stopped":
            return {"id": task, "status": state, "subtasks": []}
        return _completed(task)

    for _ in range(3):
        reader = CodexSuperEmployeeService(storage_root=tmp_path)
        monkeypatch.setattr(reader, "_fetch_para_task", fetch)
        if not indexed:

            def unavailable(*args):
                raise HistoryIndexUnavailable

            monkeypatch.setattr(reader._messages.history_index, "read", unavailable)
        page = reader.group_task_messages(user_id=1, task_ids={"stopped", "second"})
        [stopped] = [m for m in page if m["task_id"] == "stopped"]
        assert stopped["kind"] == "dispatcher"
        assert stopped["status"] == stopped["task_status"] == "cancelled"
        assert "已取消" in stopped["body"]
        assert any("result second" in m["body"] for m in page)
    assert Counter(observations) == {"stopped": 1, "second": 1}


def test_cancelled_prefix_keeps_uncertain_dispatch_eligible(tmp_path, monkeypatch):
    service = CodexSuperEmployeeService(storage_root=tmp_path)
    service._append_messages(
        [
            dict(_dispatch("prefix"), status="dispatch_unknown", reconciliation_required=True),
            dict(_dispatch("legacy"), status="cancelled", task_status="cancelled"),
        ]
    )
    observed = []

    def fetch(task):
        observed.append(task)
        return {"id": task, "status": "cancelled"}

    for _ in range(2):
        reader = CodexSuperEmployeeService(storage_root=tmp_path)
        monkeypatch.setattr(reader, "_fetch_para_task", fetch)
        page = reader.group_task_messages(user_id=1, task_ids={"prefix", "legacy"})
        [prefix] = [m for m in page if m["task_id"] == "prefix"]
        assert prefix["status"] == "dispatch_unknown"
        assert prefix["reconciliation_required"] and not prefix.get("cancellation_confirmed")
        [legacy] = [m for m in page if m["task_id"] == "legacy"]
        assert "已取消" in legacy["body"]
    assert Counter(observed) == {"prefix": 2, "legacy": 1}
