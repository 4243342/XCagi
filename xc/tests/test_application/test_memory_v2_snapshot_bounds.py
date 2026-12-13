"""Snapshot readback uses the writer's capacity and preserves invalid originals."""

from __future__ import annotations

import json
import logging
from contextlib import nullcontext

import pytest

from app.application.memory_v2_facade import _memory_snapshot
from app.domain.user_memory.records import UserMemory
from app.infrastructure.user_memory.json_storage import (
    JsonMemoryStorage,
    MemorySnapshotCapacityError,
    MemorySnapshotIntegrityError,
)
from app.infrastructure.user_memory.persistence import MemoryRepository


@pytest.mark.parametrize("capacity_delta", [-1, 0, 1])
def test_memory_snapshot_uses_shared_utf8_byte_capacity(tmp_path, monkeypatch, capacity_delta):
    payload = {"owner": {"user_id": "owner", "preferences": {"note": "中文边界"}}}
    original = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    path = tmp_path / "memory.json"
    path.write_bytes(original)
    monkeypatch.setattr(JsonMemoryStorage, "MAX_SNAPSHOT_BYTES", len(original) + capacity_delta)

    if capacity_delta < 0:
        with pytest.raises(MemorySnapshotCapacityError, match="memory_snapshot_capacity_exceeded"):
            _memory_snapshot(JsonMemoryStorage, path)
    else:
        result = _memory_snapshot(JsonMemoryStorage, path)
        assert result["owner"].user_id == "owner"
        assert result["owner"].preferences == payload["owner"]["preferences"]
    assert path.read_bytes() == original


def test_memory_snapshot_empty_file_remains_invalid(tmp_path):
    path = tmp_path / "empty.json"
    path.write_bytes(b"")
    with pytest.raises(ValueError, match="not a bounded regular file") as error:
        _memory_snapshot(JsonMemoryStorage, path)
    assert not isinstance(error.value, MemorySnapshotCapacityError)
    assert path.read_bytes() == b""


def _snapshot_storage(path):
    return JsonMemoryStorage(
        path,
        lock=nullcontext,
        deserialize=UserMemory.from_dict,
        temporary_id=lambda: "test",
    )


@pytest.mark.parametrize(
    "original",
    [
        b'{"A":{"user_id":"B"}}',
        b'{"A":{"user_id":"A"},"A":{"user_id":"A"}}',
        b'{"A":{"user_id":"B","user_id":"A"}}',
        b'{"A":{"user_id":"A","memory_v2_records":[{"status":"deleted","status":"active"}]}}',
        br'{"A":{"user_id":"A"},"\u0041":{"user_id":"A"}}',
        b'{"A":{}}',
        b'{"A":{"user_id":1}}',
        b'{"A":[]}',
    ],
)
def test_memory_snapshot_rejects_ambiguous_authority_without_rewriting(tmp_path, original):
    path = tmp_path / "memory.json"
    path.write_bytes(original)
    storage = _snapshot_storage(path)
    with pytest.raises(MemorySnapshotIntegrityError):
        storage.read()
    with pytest.raises(MemorySnapshotIntegrityError):
        _memory_snapshot(JsonMemoryStorage, path)
    repository = MemoryRepository(
        storage_type="json",
        memory_path=path,
        backend=storage,
        new_memory=UserMemory,
        now=lambda: "2026-12-13",
        logger=logging.getLogger(__name__),
    )
    with pytest.raises(MemorySnapshotIntegrityError):
        repository.get_memory("A")
    with pytest.raises(MemorySnapshotIntegrityError):
        repository.save_memory("A", UserMemory("A"))
    assert path.read_bytes() == original


def test_memory_snapshot_normal_owners_remain_independent(tmp_path):
    path = tmp_path / "memory.json"
    payload = {
        "A": {"user_id": "A", "preferences": {"note": "a"}},
        "B": {"user_id": "B", "preferences": {"note": "b"}},
    }
    original = json.dumps(payload).encode("utf-8")
    path.write_bytes(original)
    for result in (_snapshot_storage(path).read(), _memory_snapshot(JsonMemoryStorage, path)):
        assert set(result) == {"A", "B"}
        assert result["A"].preferences == {"note": "a"}
        assert result["B"].preferences == {"note": "b"}
    assert path.read_bytes() == original


def test_memory_snapshot_rejects_deserializer_owner_mismatch():
    with pytest.raises(MemorySnapshotIntegrityError):
        JsonMemoryStorage.parse_snapshot(
            '{"A":{"user_id":"A"}}', deserialize=lambda _: UserMemory("B")
        )
