"""Bounded reads and original dispatch recovery through the production history repository."""

import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from app.application.codex_super_employee_service import CodexSuperEmployeeService
from app.application.message_repository import MessageRepository
from app.application.super_employee.common import DISPATCHER_MESSAGE_KIND


def test_cold_owner_page_and_old_dispatch_use_bounded_decrypts(tmp_path, monkeypatch):
    first = CodexSuperEmployeeService(storage_root=tmp_path)
    first._append_messages(
        [
            {
                "user_id": 1,
                "role": "system",
                "kind": DISPATCHER_MESSAGE_KIND,
                "dispatcher": "para_api",
                "task_id": "owned",
                "status": "running",
                "dispatch_request_id": "original",
                "body": "before",
            },
            *(
                {"user_id": 2, "role": "assistant", "body": f"other-{i}", "status": "completed"}
                for i in range(2048)
            ),
            {"user_id": 1, "role": "assistant", "body": "settled"},
        ]
    )
    service = CodexSuperEmployeeService(storage_root=tmp_path)
    fetched = []

    def fetch(task_id):
        fetched.append(task_id)
        return {
            "id": task_id,
            "status": "completed",
            "subtasks": [
                {"id": "sub", "status": "completed", "title": "original result"},
            ],
        }

    monkeypatch.setattr(service, "_fetch_para_task", fetch)
    decoded = []
    original_decode = MessageRepository.decode_line

    def read(line, cipher):
        row = original_decode(line, cipher)
        if row:
            decoded.append(row["user_id"])
        return row

    monkeypatch.setattr(MessageRepository, "decode_line", staticmethod(read))
    (result,) = service.list_messages(user_id=1, limit=1)
    assert fetched == ["owned"]
    assert result["task_id"] == "owned" and result["subtask_id"] == "sub"
    assert decoded.count(2) == 0 and 0 < len(decoded) <= 6
    decoded.clear()
    assert service.list_messages(user_id=1, limit=2)[-1] == result
    assert fetched == ["owned"] and decoded == [1, 1]
    decoded.clear()
    assert service.list_messages(user_id=999, limit=1) == [] and decoded == []
    assert service.list_messages(user_id=2, limit=1)[0]["body"] == "other-2047"


def test_legacy_corrupt_and_concurrent_append_preserve_original_source(tmp_path):
    service = CodexSuperEmployeeService(storage_root=tmp_path)
    source = service._messages.messages_path
    old = {"user_id": 1, "role": "assistant", "body": "old private row"}
    source.write_bytes(json.dumps(old).encode() + b"\ncorrupt\xff\n")
    assert service.list_messages(user_id=1, limit=1)[0]["body"] == old["body"]
    assert source.read_bytes().endswith(b"corrupt\xff\n")
    services = [CodexSuperEmployeeService(storage_root=tmp_path) for _ in range(4)]

    def append(i):
        state = services[i]
        state._append_messages([{"user_id": i + 2, "role": "assistant", "body": str(i)}])
        return state.list_messages(user_id=i + 2, limit=1)[0]["body"]

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(append, range(4))) == ["0", "1", "2", "3"]
    rows = service._messages.read_all_message_rows()
    assert rows[0] == old and {row["user_id"] for row in rows} == {1, 2, 3, 4, 5}
    assert b"old private row" not in service._messages.history_index.path.read_bytes()


def test_saturated_history_fails_quickly_and_releases_worker_slots():
    import asyncio
    from threading import BoundedSemaphore, Event

    from app.fastapi_routes.mobile_extensions.routes_super_employee import SuperEmployeeRoutes

    async def exercise():
        routes = object.__new__(SuperEmployeeRoutes)
        routes._history_slots = BoundedSemaphore(1)
        started, release = Event(), Event()

        def read(*_):
            started.set()
            assert release.wait(3)
            return "owned page"

        routes._messages = read
        active = asyncio.create_task(routes._history_read(None, "codex", 1, None, "", ""))
        assert await asyncio.to_thread(started.wait, 3)
        try:
            busy = await asyncio.wait_for(routes._history_read(None, "codex", 1, None, "", ""), 0.5)
            assert busy.status_code == 503 and busy.headers["Retry-After"] == "1"
        finally:
            release.set()
        assert await active == "owned page"
        assert await routes._history_read(None, "codex", 1, None, "", "") == "owned page"

    asyncio.run(exercise())


@pytest.mark.parametrize("size", [1, 64, 256])
def test_recovery_only_shifts_offsets_when_ciphertext_width_changes(tmp_path, size):
    from app.infrastructure.persistence.super_employee_history_index import RecoveryRows

    service = CodexSuperEmployeeService(storage_root=tmp_path)
    original = [{"user_id": owner, "role": "assistant", "body": "x" * 64} for owner in (1, 2, 1, 2)]
    service._append_messages(original)
    repository = service._messages
    index = repository.history_index
    expected = [dict(row) for row in original]
    for position in (0, 2):
        expected[position]["body"] = "y" * size

    with repository.history_lock, index.open(repository._history_version(), rebuild=True) as db:
        offsets = db.execute(
            "SELECT n,pos,width FROM rows WHERE owner=? ORDER BY n", (index.tag(1),)
        ).fetchall()
        assert len(offsets) == 2
        with repository.messages_path.open("rb") as stream:
            work = RecoveryRows(index, db, offsets, 1, stream)
        for row in work:
            row["body"] = "y" * size
        statements = []
        db.set_trace_callback(statements.append)
        index.store_recovery(db, work)
        db.set_trace_callback(None)
        shifts = [sql for sql in statements if sql.startswith("UPDATE rows SET pos=pos+")]
        assert len(shifts) == (0 if size == 64 else 2)
        with repository.messages_path.open("rb") as stream:
            for pos, width in db.execute("SELECT pos,width FROM rows ORDER BY n"):
                stream.seek(pos)
                row = repository.decode_line(stream.read(width), index.cipher)
                assert row == expected.pop(0)
        assert not expected

    assert repository.read_all_message_rows() == [
        {**row, "body": "y" * size} if row["user_id"] == 1 else row for row in original
    ]


@pytest.mark.parametrize("indexed", [True, False])
def test_running_task_rotation_reaches_old_result_amid_new_arrivals(tmp_path, monkeypatch, indexed):
    from app.infrastructure.persistence.super_employee_history_index import (
        HistoryIndex,
        HistoryIndexUnavailable,
    )

    if not indexed:

        def unavailable(*args):
            raise HistoryIndexUnavailable

        monkeypatch.setattr(HistoryIndex, "read", unavailable)

    def row(n, owner=1):
        return {
            "user_id": owner,
            "role": "system",
            "kind": DISPATCHER_MESSAGE_KIND,
            "dispatcher": "para_api",
            "task_id": f"task-{n}",
            "status": "running",
            "dispatch_request_id": f"request-{n}",
            "body": "pending",
        }

    service = CodexSuperEmployeeService(storage_root=tmp_path)
    service._append_messages([row(n) for n in range(1, 18)] + [row(99, 2)])
    observed = []

    def fetch(task_id):
        observed.append(task_id)
        if task_id == "task-1":
            return {
                "id": task_id,
                "status": "completed",
                "subtasks": [{"id": "sub", "status": "completed", "title": "original result"}],
            }
        return None

    for newest in (17, 27, 37):
        service = CodexSuperEmployeeService(storage_root=tmp_path)
        if newest != 17:
            service._append_messages([row(n) for n in range(newest - 9, newest + 1)])
        monkeypatch.setattr(service, "_fetch_para_task", fetch)
        observed.clear()
        page = service.list_messages(user_id=1, limit=1)
        assert 1 <= len(observed) <= 8
        assert observed[0] == f"task-{newest}"
        assert "task-99" not in observed
    assert "task-1" in observed
    assert page[0]["dispatch_request_id"] == "request-1"
    assert page[0]["subtask_id"] == "sub"
    assert page[0]["status"] == "completed"


def test_ack_and_progress_rounds_do_not_displace_each_other(tmp_path, monkeypatch):
    service = CodexSuperEmployeeService(storage_root=tmp_path)
    service._append_messages(
        [
            {
                "user_id": 7,
                "role": "system",
                "kind": DISPATCHER_MESSAGE_KIND,
                "dispatcher": "para_api",
                "status": "dispatch_pending" if n > 8 else "running",
                "task_id": str(n),
                "dispatch_request_id": str(n),
                "body": "waiting",
            }
            for n in range(1, 18)
        ]
    )
    for expected_ack, expected_tasks in (
        (list(range(17, 9, -1)), list(range(17, 9, -1))),
        ([9], [17, 9, 8, 7, 6, 5, 4, 3]),
        (list(range(17, 9, -1)), [17, 2, 1]),
    ):
        service = CodexSuperEmployeeService(storage_root=tmp_path)
        acks, tasks = [], []
        monkeypatch.setattr(
            service._sync,
            "read_dispatch_receipt",
            lambda **kw: acks.append(int(kw["request_id"])),
        )
        monkeypatch.setattr(service, "_fetch_para_task", lambda task: tasks.append(int(task)))
        service.list_messages(user_id=7)
        assert acks == expected_ack
        assert tasks == expected_tasks
