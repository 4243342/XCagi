"""Own the JSON file lock and atomic replacement of serialized memory snapshots."""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any

from app.application.user_memory.protocols import JsonObject
from app.domain.user_memory.records import UserMemory


class MemorySnapshotCapacityError(ValueError):
    """The original JSON authority exceeds its supported verification capacity."""


class MemorySnapshotIntegrityError(ValueError):
    """The original snapshot contains ambiguous or conflicting owner identities."""


class JsonMemoryStorage:
    MAX_SNAPSHOT_BYTES = 32 * 1024 * 1024

    def __init__(
        self,
        path: Path,
        *,
        lock: Callable[[], AbstractContextManager[None]],
        deserialize: Callable[[JsonObject], UserMemory],
        temporary_id: Callable[[], str],
    ) -> None:
        self.path = path
        self.lock = lock
        self.deserialize = deserialize
        self.temporary_id = temporary_id

    def read(self) -> dict[str, UserMemory]:
        if not self.path.exists():
            return {}
        with self.path.open("r", encoding="utf-8") as stream:
            return self.parse_snapshot(stream.read(), deserialize=self.deserialize)

    @staticmethod
    def _unique_members(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        data: dict[str, Any] = {}
        for key, value in pairs:
            if key in data:
                raise MemorySnapshotIntegrityError("memory snapshot contains duplicate JSON members")
            data[key] = value
        return data

    @classmethod
    def parse_snapshot(
        cls, content: str, *, deserialize: Callable[[JsonObject], UserMemory] = UserMemory.from_dict
    ) -> dict[str, UserMemory]:
        """Parse the original JSON authority without silently overwriting members."""
        return cls.decode_snapshot(
            json.loads(content, object_pairs_hook=cls._unique_members), deserialize=deserialize
        )

    @staticmethod
    def decode_snapshot(
        data: Any, *, deserialize: Callable[[JsonObject], UserMemory] = UserMemory.from_dict
    ) -> dict[str, UserMemory]:
        """Decode an already opened snapshot without creating users or writing caches."""
        if not isinstance(data, dict):
            raise ValueError("memory store must contain an object")
        memories: dict[str, UserMemory] = {}
        for user_id, value in data.items():
            if not isinstance(value, dict) or value.get("user_id") != user_id:
                raise MemorySnapshotIntegrityError("memory snapshot owner mismatch")
            memory = deserialize(value)
            if memory.user_id != user_id:
                raise MemorySnapshotIntegrityError("memory snapshot owner mismatch")
            memories[user_id] = memory
        return memories

    def write(self, memories: dict[str, UserMemory]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        data = {user_id: memory.to_dict() for user_id, memory in memories.items()}
        temporary = self.path.with_name(f".{self.path.name}.{self.temporary_id()}.tmp")
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        descriptor_owned = True
        try:
            stream = os.fdopen(descriptor, "w", encoding="utf-8", newline="")
            descriptor_owned = False
            with stream:
                size = 0
                for chunk in json.JSONEncoder(ensure_ascii=False, indent=2).iterencode(data):
                    size += len(chunk.encode("utf-8"))
                    if size > self.MAX_SNAPSHOT_BYTES:
                        raise MemorySnapshotCapacityError("memory_snapshot_capacity_exceeded")
                    stream.write(chunk)
                stream.flush()
                os.fsync(stream.fileno())
            # Validate the actual serialized snapshot before publishing it.
            with temporary.open("r", encoding="utf-8") as pending:
                self.parse_snapshot(pending.read(), deserialize=self.deserialize)
            os.replace(temporary, self.path)
            if os.name == "posix":
                directory = os.open(self.path.parent, os.O_RDONLY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
        finally:
            if descriptor_owned:
                try:
                    os.close(descriptor)
                except OSError:
                    pass
            temporary.unlink(missing_ok=True)
