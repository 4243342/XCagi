"""A bad or unrelated room must not interfere with a healthy room of the same ID."""

from copy import deepcopy

import pytest

from app.infrastructure.tenant_scope import tenant_scope
from tests.test_application.test_ai_group_chat_service import make_service


@pytest.mark.parametrize(
    "damage",
    [
        {"user_id": ["unknown"]},
        {"user_id": "1.5"},
        {"user_id": True},
        {"user_id": 1.5},
        {"tenant_id": 22},
        {"tenant_id": None},
        {"members": 7},
        {"members": None},
    ],
)
def test_reopen_catalog_preserves_unknown_room_and_compacts_healthy_duplicates(tmp_path, damage):
    with tenant_scope(11):
        service = make_service(tmp_path)
        own = {
            "id": "dept:work",
            "name": "原群",
            "department_key": "work",
            "user_id": 1,
            "tenant_id": 11,
            "members": [{"employee_id": "first"}],
        }
        other = {**own, "name": "旧群", "members": [{"employee_id": "other"}], **damage}
        duplicate = {**own, "user_id": "1", "members": [{"employee_id": "second"}]}
        service._rewrite_groups([deepcopy(other), own, duplicate])
        identity = {"user_id": 1, "group_id": own["id"]}
        for _ in range(2):
            reader = make_service(
                tmp_path, employees=lambda: [{"employee_id": "third", "department_key": "work"}]
            )
            [room] = reader.list_groups(user_id=1)
            assert room["name"] == "原群"
            members = {m["employee_id"] for m in room["members"]}
            assert {"first", "second", "third"} <= members
            assert "other" not in members
            reader.toggle_pinned(**identity)
            assert reader.get_messages(**identity) == []
            assert len(reader._all_groups()) == 2
            assert other in reader._all_groups()
        reader.delete_group(**identity)
        assert reader._all_groups() == [other]


@pytest.mark.parametrize("invalid", [["bad"], "unknown", True, 1.5, -3])
def test_unread_count_is_display_only_until_owner_updates_it(tmp_path, invalid):
    service = make_service(tmp_path)
    room = service.create_group(user_id=1, name="原群")
    [row] = service._all_groups()
    row["unread_count"] = invalid
    service._rewrite_groups([row])
    [reopened] = service.list_groups(user_id=1)
    assert reopened["unread_count"] == 0
    assert service._all_groups()[0]["unread_count"] == invalid
    assert service.mark_unread(user_id=1, group_id=room["id"])["unread_count"] == 1


@pytest.mark.parametrize(
    "raw",
    [b'{"partial":', b'{"text":"\xff"}', b"[" * 40000 + b"]" * 40000],
    ids=["partial", "encoding", "deep"],
)
def test_damaged_catalog_line_survives_other_room_updates(tmp_path, raw):
    service = make_service(tmp_path)
    first = service.create_group(user_id=1, name="原群")
    with service._groups_path.open("ab") as stream:
        stream.write(raw)
    second = service.create_group(user_id=1, name="新群")
    assert {r["id"] for r in service.list_groups(user_id=1)} == {first["id"], second["id"]}
    service.toggle_pinned(user_id=1, group_id=second["id"])
    service.delete_group(user_id=1, group_id=first["id"])
    assert service._groups_path.read_bytes().splitlines().count(raw) == 1
    [remaining] = make_service(tmp_path).list_groups(user_id=1)
    assert remaining["id"] == second["id"] and remaining["is_pinned"]


def test_interrupted_catalog_rewrite_keeps_previous_rooms(tmp_path, monkeypatch):
    from app.application.group_chat import storage

    service = make_service(tmp_path)
    room = service.create_group(user_id=1, name="原群")
    before = service._groups_path.read_bytes()

    def fail(_row):
        raise OSError("interrupted write")

    monkeypatch.setattr(storage, "_safe_json_line", fail)
    with pytest.raises(OSError, match="interrupted write"):
        service.toggle_pinned(user_id=1, group_id=room["id"])
    assert service._groups_path.read_bytes() == before


def test_creating_a_room_during_catalog_replacement_keeps_both_updates(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor, wait
    from threading import Event

    from app.application.group_chat import storage

    first, second = make_service(tmp_path), make_service(tmp_path)
    room = first.create_group(user_id=1, name="原群")
    writing, release, creating = Event(), Event(), Event()
    encode = storage._safe_json_line

    def pause(row):
        if row.get("id") == room["id"]:
            writing.set()
            assert release.wait(timeout=5)
        return encode(row)

    def create():
        creating.set()
        return second.create_group(user_id=1, name="新群")

    monkeypatch.setattr(storage, "_safe_json_line", pause)
    with ThreadPoolExecutor(max_workers=2) as pool:
        update = pool.submit(first.toggle_pinned, user_id=1, group_id=room["id"])
        try:
            assert writing.wait(timeout=3)
            addition = pool.submit(create)
            assert creating.wait(timeout=3)
            wait([addition], timeout=0.3)
        finally:
            release.set()
        assert update.result(timeout=3)["is_pinned"]
        added = addition.result(timeout=3)
    saved = {row["id"]: row for row in first._all_groups()}
    assert set(saved) == {room["id"], added["id"]}
    assert saved[room["id"]]["is_pinned"]


def test_concurrent_member_and_pin_changes_use_fresh_room(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor, wait
    from threading import Event

    first, second = make_service(tmp_path), make_service(tmp_path)
    room = first.create_group(user_id=1, name="原群")
    identity = {"user_id": 1, "group_id": room["id"]}
    writing, release, adding = Event(), Event(), Event()
    rewrite = first._rewrite_groups

    def pause(rows):
        writing.set()
        assert release.wait(timeout=5)
        rewrite(rows)

    def add():
        adding.set()
        return second.add_member(**identity, member={"employee_id": "worker"})

    monkeypatch.setattr(first, "_rewrite_groups", pause)
    with ThreadPoolExecutor(max_workers=2) as pool:
        pin = pool.submit(first.toggle_pinned, **identity)
        try:
            assert writing.wait(timeout=3)
            addition = pool.submit(add)
            assert adding.wait(timeout=3)
            wait([addition], timeout=0.3)
        finally:
            release.set()
        assert pin.result(timeout=3)["is_pinned"]
        addition.result(timeout=3)
    [saved] = make_service(tmp_path)._user_groups(1)
    assert saved["is_pinned"]
    assert "worker" in {m["employee_id"] for m in saved["members"]}


@pytest.mark.asyncio
async def test_post_can_yield_while_another_client_updates_members(tmp_path):
    import asyncio

    first, second = make_service(tmp_path), make_service(tmp_path)
    room = first.create_group(user_id=1, name="原群")
    with first._storage.catalog_lock:
        pending = asyncio.create_task(
            second.post_message(user_id=1, group_id=room["id"], text="你好")
        )
        await asyncio.sleep(0)
        assert not second._read_messages()
    result = await asyncio.wait_for(pending, timeout=5)
    assert result["messages"][0]["body"] == "你好"
