"""Simultaneous client polls must not publish the same team result twice."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from app.application.group_chat.work_dispatch import GROUP_CONTRACT_PROTOCOL, WorkDispatch
from tests.test_application.test_ai_group_chat_service import make_service


def _order(service, name):
    group = service.create_group(user_id=1, name=name)
    identity = {"user_id": 1, "group_id": group["id"]}
    order = service._message_row(
        **identity,
        role="ai",
        sender_id="ai-group-dispatcher",
        sender_name="调度",
        sender_avatar="",
        body=name,
        kind="work_order",
        work_order_id=name,
        payload={
            "protocol": GROUP_CONTRACT_PROTOCOL,
            "task_id": "group_work_" + name,
            "task": name,
            "branch_context": "",
            "assignments": [
                {"employee_id": who, "employee_name": who, "task": name, "focus": name}
                for who in ("甲", "乙")
            ],
        },
    )
    service._append_messages([order])
    return identity


def _reports(order):
    return [
        WorkDispatch._report(
            order,
            assignment,
            status="done",
            success=True,
            business_success=True,
            summary="完成核对",
            raw={
                "task_id": assignment["employee_id"],
                "agent_run_id": "original",
                "parent_status": "completed",
                "verification_source": "original_sql",
            },
        )
        for assignment in order["payload"]["assignments"]
    ]


def test_second_client_reads_immediately_while_first_refreshes(tmp_path, monkeypatch):
    first, second = make_service(tmp_path), make_service(tmp_path)
    current = _order(first, "核对")
    other = _order(first, "审核")
    started, release = Event(), Event()
    reads = []

    def pause(order):
        started.set()
        assert release.wait(timeout=10)
        return _reports(order)

    def observe(order):
        reads.append(order["work_order_id"])
        return _reports(order)

    monkeypatch.setattr(first._work_dispatch, "_read_contract_reports", pause)
    monkeypatch.setattr(second._work_dispatch, "_read_contract_reports", observe)
    with ThreadPoolExecutor(max_workers=2) as pool:
        refresh = pool.submit(first.get_messages, **current)
        try:
            assert started.wait(timeout=5)
            snapshot = pool.submit(second.get_messages, **current).result(timeout=3)
            assert second.get_messages(**other)[-1]["kind"] == "work_acceptance"
        finally:
            release.set()
        refresh.result(timeout=5)
    kinds = [
        row["kind"] for row in second._read_messages() if row["group_id"] == current["group_id"]
    ]
    assert kinds.count("work_acceptance") == 1
    assert kinds.count("work_progress_summary") == 1
    assert kinds.count("work_progress") == 2
    assert reads == ["审核"]
    assert [row["kind"] for row in snapshot] == ["work_order"]
    assert [row["kind"] for row in second.get_messages(**current)] == kinds


def test_interrupted_refresh_releases_group_for_next_client(tmp_path, monkeypatch):
    first, second = make_service(tmp_path), make_service(tmp_path)
    identity = _order(first, "核对")

    def fail(order):
        raise OSError("interrupted read")

    monkeypatch.setattr(first._work_dispatch, "_read_contract_reports", fail)
    monkeypatch.setattr(second._work_dispatch, "_read_contract_reports", _reports)
    with pytest.raises(OSError, match="interrupted read"):
        first.get_messages(**identity)
    assert second.get_messages(**identity)[-1]["kind"] == "work_acceptance"


def test_busy_group_does_not_query_employee_twice_or_block_other_owner(tmp_path, monkeypatch):
    first, second = make_service(tmp_path), make_service(tmp_path)
    identity = _order(first, "进度")
    first._append_group({**first._user_groups(1)[0], "user_id": 2})
    calls = []
    started, release = Event(), Event()

    def wait_for_employee(**kwargs):
        started.set()
        assert release.wait(timeout=10)

    monkeypatch.setattr(first._work_dispatch, "_read_contract_reports", lambda _: [])
    monkeypatch.setattr(first, "_sync_super_employee_progress_for_group", wait_for_employee)
    monkeypatch.setattr(
        second, "_sync_super_employee_progress_for_group", lambda **kw: calls.append(kw)
    )
    with ThreadPoolExecutor(max_workers=2) as pool:
        refresh = pool.submit(first.get_messages, **identity)
        try:
            assert started.wait(timeout=5)
            assert pool.submit(second.get_messages, **identity).result(timeout=3)
            second.get_messages(user_id=2, group_id=identity["group_id"])
            second.get_messages(user_id=1, group_id="missing")
        finally:
            release.set()
        refresh.result(timeout=5)
    assert calls == [{"user_id": 2, "group_id": identity["group_id"]}]
