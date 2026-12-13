"""Restart between persisting a legacy team result and its acceptance."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace

import pytest

from app.application.ai_group_chat_service import AiGroupChatService
from app.infrastructure.tenant_scope import tenant_scope
from tests.test_application.test_ai_group_chat_service import (
    _shared_setup_acceptance_0,
    make_service,
)


def _finished(service, identity, status, task_id="t1"):
    return service._message_row(
        **identity,
        role="ai",
        sender_id="codex-super-employee",
        sender_name="组员",
        sender_avatar="",
        body="共三条记录",
        kind="relay_work_report",
        status=status,
        work_order_id="first",
        payload={"raw": {"task_id": task_id}, "status": status},
    )


@pytest.mark.parametrize("status", ["completed", "failed", "cancelled"])
def test_reopen_recovers_missing_acceptance_once(tmp_path, monkeypatch, status):
    service = make_service(tmp_path)
    group = service.create_group(user_id=1, name="协作")
    identity = {"user_id": 1, "group_id": group["id"]}
    _shared_setup_acceptance_0(service, "first", group, "接单", "汇总", "汇总", "t1")
    original = service._append_messages

    def lose_acceptance(rows):
        if rows[0]["kind"] == "work_acceptance":
            raise OSError("simulated interruption")
        original(rows)

    monkeypatch.setattr(service, "_append_messages", lose_acceptance)
    with pytest.raises(OSError, match="simulated interruption"):
        service.append_relay_work_report(
            task={
                "created_by_user_id": 1,
                "task_id": "t1",
                "status": status,
                "result": {"summary": "共三条记录"},
                "payload": {
                    "context": {
                        "source": "mobile_ai_group",
                        "work_order_id": "first",
                        "employee_id": "codex-super-employee",
                        "group_id": group["id"],
                    }
                },
            }
        )
    assert service._read_messages()[-1]["kind"] == "relay_work_report"

    def unexpected(*args, **kwargs):
        pytest.fail("a durable result must not be fetched or dispatched again")

    monkeypatch.setattr(AiGroupChatService, "_mobile_relay_service", staticmethod(unexpected))
    monkeypatch.setattr(AiGroupChatService, "_super_employee_service", staticmethod(unexpected))
    barrier = Barrier(2)

    def reopen(_):
        reader = make_service(tmp_path)
        barrier.wait(timeout=10)
        reader.get_messages(**identity)

    with ThreadPoolExecutor(max_workers=2) as workers:
        list(workers.map(reopen, range(2)))
    history = make_service(tmp_path).get_messages(**identity)
    assert sum(m["kind"] == "relay_work_report" for m in history) == 1
    [receipt] = [m for m in history if m["kind"] == "work_acceptance"]
    assert receipt["status"] == ("completed" if status == "completed" else "needs_review")
    assert receipt["payload"]["task_ids"] == ["t1"]


def test_same_task_in_other_tenant_does_not_settle_or_hide_current_work(tmp_path, monkeypatch):
    with tenant_scope(11):
        service = make_service(tmp_path)
        group = service.create_group(user_id=1, name="协作")
        identity = {"user_id": 1, "group_id": group["id"]}
        _shared_setup_acceptance_0(service, "first", group, "接单", "汇总", "汇总", "t1")
    with tenant_scope(22):
        other = make_service(tmp_path)
        other._append_messages([_finished(other, identity, "completed")])
    reads = []
    monkeypatch.setattr(AiGroupChatService, "_mobile_relay_service", staticmethod(SimpleNamespace))
    monkeypatch.setattr(
        AiGroupChatService,
        "_super_employee_service",
        staticmethod(
            lambda _: SimpleNamespace(list_messages=lambda **kw: reads.append(kw["user_id"]) or [])
        ),
    )
    history = service.get_messages(**identity)
    assert reads == [1]
    assert not any(m["kind"] == "work_acceptance" for m in history)
    assert service._append_work_acceptance_if_ready(**identity, work_order_id="first") is None


def test_missing_peer_and_busy_writer_defer_acceptance_until_next_poll(tmp_path, monkeypatch):
    from filelock import FileLock

    service = make_service(tmp_path)
    group = service.create_group(user_id=1, name="协作")
    identity = {"user_id": 1, "group_id": group["id"]}
    _shared_setup_acceptance_0(service, "first", group, "已接单", "汇总", "汇总", "t1")
    peer = _finished(service, identity, "running", "t2")
    peer["kind"] = "work_report"
    unrelated = _finished(service, identity, "completed", "t2")
    unrelated["work_order_id"] = "unrelated"
    service._append_messages([peer, _finished(service, identity, "completed"), unrelated])
    monkeypatch.setattr(AiGroupChatService, "_mobile_relay_service", staticmethod(SimpleNamespace))
    monkeypatch.setattr(
        AiGroupChatService,
        "_super_employee_service",
        staticmethod(lambda _: SimpleNamespace(list_messages=lambda **kw: [])),
    )
    assert not any(m["kind"] == "work_acceptance" for m in service.get_messages(**identity))
    service._append_messages([_finished(service, identity, "failed", "t2")])
    with FileLock(service._work_reports.acceptance_lock):
        assert not any(m["kind"] == "work_acceptance" for m in service.get_messages(**identity))
    [receipt] = service.get_messages(**identity, limit=1)
    assert receipt["kind"] == "work_acceptance"
    assert receipt["status"] == "needs_review"
    assert receipt["payload"]["task_ids"] == ["t1", "t2"]
    assert receipt["payload"]["completed"] == 1


def test_foreign_order_receipt_does_not_end_polling_for_same_task_id(tmp_path, monkeypatch):
    service = make_service(tmp_path)
    group = service.create_group(user_id=1, name="接单")
    identity = {"user_id": 1, "group_id": group["id"]}
    _shared_setup_acceptance_0(service, "first", group, "已接单", "汇总", "汇总", "t1")
    unrelated = _finished(service, identity, "completed")
    unrelated["work_order_id"] = "unrelated"
    service._append_messages([unrelated])
    calls = []

    def get_task(*, user_id, task_id):
        calls.append((user_id, task_id))
        return {
            "created_by_user_id": user_id,
            "task_id": task_id,
            "status": "failed",
            "payload": {
                "context": {
                    "source": "mobile_ai_group",
                    "work_order_id": "first",
                    "employee_id": "codex-super-employee",
                    "group_id": group["id"],
                }
            },
        }

    monkeypatch.setattr(
        AiGroupChatService,
        "_mobile_relay_service",
        staticmethod(lambda: SimpleNamespace(get_task=get_task)),
    )
    monkeypatch.setattr(
        AiGroupChatService,
        "_super_employee_service",
        staticmethod(lambda _: SimpleNamespace(list_messages=lambda **kw: [])),
    )
    service.get_messages(**identity)
    history = service.get_messages(**identity)
    assert calls == [(1, "t1")]
    [receipt] = [m for m in history if m["kind"] == "work_acceptance"]
    assert receipt["status"] == "needs_review"
    assert receipt["work_order_id"] == "first"


@pytest.mark.parametrize(
    "damage", ["order", "report", "assignments", "employee", "owner", "fraction"]
)
def test_bad_old_order_keeps_other_team_receipts_readable(tmp_path, damage):
    from app.application.group_chat.work_dispatch import GROUP_CONTRACT_PROTOCOL

    service = make_service(tmp_path)
    group = service.create_group(user_id=1, name="协作")
    identity = {"user_id": 1, "group_id": group["id"]}
    old = _finished(service, identity, "completed", "old-task")
    old.update(kind="work_order", work_order_id="old")
    if damage in ("order", "report"):
        old.update(kind="work_" + damage, payload=["broken"])
    elif damage in ("assignments", "employee"):
        old["payload"] = {"protocol": GROUP_CONTRACT_PROTOCOL}
        if damage == "employee":
            old["payload"]["assignments"] = [{}]
    else:
        old.update(user_id=["unknown"] if damage == "owner" else 1.5)
    service._append_messages([old])
    _shared_setup_acceptance_0(service, "first", group, "接单", "汇总", "汇总", "t1")
    service._append_messages([_finished(service, identity, "completed")])
    for _ in range(2):
        reader = make_service(tmp_path)
        history = reader.get_messages(**identity)
        receipts = [row for row in history if row.get("kind") == "work_acceptance"]
        assert [r["work_order_id"] for r in receipts] == ["first"]
        if damage in ("owner", "fraction"):
            assert all(row["id"] != old["id"] for row in history)
        assert any(row["id"] == group["id"] for row in reader.list_groups(user_id=1))
        assert reader._read_messages()[0] == old
