"""Persistent dataset snapshots and atomic store serialization."""

from __future__ import annotations

import json
import math
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import uuid4

from app.application.dataset_rag.models import (
    _chunk_to_dict,
    _DatasetState,
    _dict_to_retrieved_chunk,
    _document_from_dict,
    _rebuild_job_from_dict,
    verify_disabled_chunks,
)
from app.application.dataset_rag.store_identity import _constant, _float, _pairs
from app.application.tool_execution_deadline import (
    check_invocation_deadline,
    remaining_invocation_seconds,
)
from app.domain.app_pure.dataset_rag_queue import DatasetStateLock


class DatasetSnapshotError(OSError):
    """The dataset snapshot could not be read or its publication acknowledged."""


class DatasetSnapshotCapacityError(DatasetSnapshotError):
    """The original snapshot exceeds the supported read/write byte capacity."""


def _read_snapshot(path: Path) -> Any:
    from app.application.dataset_rag.store_identity import MAX_STORE_BYTES

    check_invocation_deadline()
    with path.open("rb") as stream:
        encoded = stream.read(MAX_STORE_BYTES + 1)
    check_invocation_deadline()
    if len(encoded) > MAX_STORE_BYTES:
        raise DatasetSnapshotCapacityError("dataset snapshot exceeds supported byte capacity")
    return json.loads(
        encoded, object_pairs_hook=_pairs, parse_constant=_constant, parse_float=_float
    )


def _load_snapshot(path: Path) -> dict[str, Any]:
    try:
        raw = _read_snapshot(path)
        # Early snapshots predate the version field. Newer formats require their owner.
        version = raw.get("version", 1) if isinstance(raw, dict) else None
        if type(version) is not int or version != 1 or not isinstance(raw.get("datasets"), dict):
            raise ValueError("invalid dataset snapshot header")
        if "store_id" in raw or "owned_commit" in raw:
            raise ValueError("bound snapshot requires its original store owner")
        return raw["datasets"]
    except FileNotFoundError:
        return {}
    except DatasetSnapshotCapacityError:
        raise
    except (OSError, ValueError, RecursionError) as exc:
        raise DatasetSnapshotError("unreadable dataset snapshot") from exc


def load_dataset_rows(path: Path) -> dict[str, list[dict[str, Any]]]:
    """Read the historical row format used by feedback, query gaps and API keys."""
    datasets = _load_snapshot(path)
    for rows in datasets.values():
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise DatasetSnapshotError("invalid dataset rows")
    return datasets


def make_dataset_row_room(rows: list[dict[str, Any]], tenant_id: str, limit: int) -> bool:
    """Keep the dataset bound without evicting another tenant or an unowned row."""
    excess = len(rows) + 1 - limit
    if excess <= 0:
        return True
    if not tenant_id:
        return False
    owned = [i for i, row in enumerate(rows) if row.get("tenant_id") == tenant_id]
    if len(owned) < excess:
        return False
    for index in reversed(owned[:excess]):
        del rows[index]
    return True


def write_dataset_snapshot(path: Path, datasets: dict[str, Any]) -> None:
    """Publish only a generation supported by ordinary and independent readers."""
    from app.application.dataset_rag.store_identity import MAX_STORE_BYTES

    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}-{uuid4().hex}")
    stream = temporary.open("xb")
    try:
        with stream:
            encoder = json.JSONEncoder(ensure_ascii=False, indent=2, allow_nan=False)
            size = 0
            for part in encoder.iterencode({"version": 1, "datasets": datasets}):
                encoded = part.encode("utf-8")
                size += len(encoded)
                if size > MAX_STORE_BYTES:
                    raise DatasetSnapshotCapacityError(
                        "dataset snapshot exceeds supported byte capacity"
                    )
                stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        check_invocation_deadline()
        temporary.replace(path)
        if os.name == "posix":
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        temporary.unlink(missing_ok=True)


def _dataset_lock_budget() -> float | None:
    check_invocation_deadline()
    remaining = remaining_invocation_seconds(math.inf)
    return None if math.isinf(remaining) else remaining


def _verify_record_owners(state: _DatasetState) -> None:
    try:
        verify_disabled_chunks(state.documents, state.chunks)
    except ValueError as exc:
        raise DatasetSnapshotError("disabled chunk identity requires review") from exc
    for key, doc in state.documents.items():
        owner = doc.metadata.get("tenant_id")
        if not key or doc.document_id != key or (owner and owner != doc.tenant_id):
            raise DatasetSnapshotError("invalid document identity or tenant")
    for chunk in state.chunks:
        metadata = chunk.metadata or {}
        key = metadata.get("document_id")
        if key:
            if not isinstance(key, str):
                raise DatasetSnapshotError("invalid chunk document identity")
            # Historical worksheet chunks can predate the document manifest.
            parent = state.documents.get(key)
            owner = metadata.get("tenant_id")
            if parent is not None and owner and owner != parent.tenant_id:
                raise DatasetSnapshotError("invalid chunk tenant")
    for key, job in state.rebuild_jobs.items():
        if not key or job.job_id != key or job.dataset_id != state.dataset_id:
            raise DatasetSnapshotError("invalid rebuild identity")


class DatasetRepository:
    """Serialize the dataset store and refresh snapshots under a process-safe lock."""

    def __init__(
        self, storage_path: Path, *, prepare_loaded_state: Callable[[_DatasetState], None]
    ) -> None:
        self.storage_path = storage_path
        self.datasets: dict[str, _DatasetState] = {}
        self._prepare_loaded_state = prepare_loaded_state
        self.lock = DatasetStateLock(self, lock_budget=_dataset_lock_budget)

    def read_committed_dataset(self, dataset_id: str) -> dict[str, Any] | None:
        # _persist_locked publishes with atomic replace: one read sees one committed
        # JSON generation, not a transaction spanning the vector index or ledger.
        # Never acquire the writer lock or run projection/recovery initialization.
        raw = _read_snapshot(self.storage_path)
        if (
            not isinstance(raw, dict)
            or type(raw.get("version")) is not int
            or raw["version"] != 1
            or not isinstance(raw.get("datasets"), dict)
        ):
            raise ValueError("invalid dataset snapshot")
        if dataset_id not in raw["datasets"]:
            return None
        payload = raw["datasets"][dataset_id]
        if not isinstance(payload, dict) or payload.get("dataset_id") != dataset_id:
            raise ValueError("invalid dataset snapshot")
        return payload

    def read_rebuild_state(self, dataset_id: str) -> _DatasetState | None:
        payload = self.read_committed_dataset(dataset_id)
        if payload is None:
            return None
        if not isinstance(payload.get("rebuild_jobs"), dict):
            raise ValueError("invalid rebuild snapshot")
        state = _DatasetState(dataset_id)
        for job_id, row in payload["rebuild_jobs"].items():
            if (
                not isinstance(row, dict)
                or not job_id
                or row.get("job_id") != job_id
                or row.get("dataset_id") != dataset_id
                or not isinstance(row.get("status"), str)
                or row.get("status")
                not in {"queued", "running", "completed", "failed", "cancelled"}
                or not isinstance(row.get("tenant_id"), str)
                or not isinstance(row.get("metadata_filter"), dict)
            ):
                raise ValueError("invalid rebuild identity")
            for name in ("document_count", "chunk_count", "attempt_count", "max_attempts"):
                value = row.get(name)
                if type(value) is not int or value < (1 if name == "max_attempts" else 0):
                    raise ValueError("invalid rebuild count")
            for name in (
                "error",
                "worker_id",
                "created_at",
                "queued_at",
                "started_at",
                "completed_at",
                "cancelled_at",
                "updated_at",
            ):
                if not isinstance(row.get(name), str):
                    raise ValueError("invalid rebuild timestamp or owner")
            if not all(row[name] for name in ("created_at", "queued_at", "updated_at")):
                raise ValueError("missing rebuild timestamp")
            state.rebuild_jobs[job_id] = _rebuild_job_from_dict(row)
        return state

    def _load_persisted_state(self) -> None:
        loaded: dict[str, _DatasetState] = {}
        for dataset_id, payload in _load_snapshot(self.storage_path).items():
            if not isinstance(payload, dict) or payload.get("dataset_id", dataset_id) != dataset_id:
                raise DatasetSnapshotError("invalid dataset identity")
            documents = payload.get("documents")
            chunks = payload.get("chunks")
            deletions = payload.get("elt_deletions", {})
            if not isinstance(deletions, dict) or any(
                not isinstance(value, str) or len(value) != 64 for value in deletions.values()
            ):
                raise DatasetSnapshotError("invalid knowledge deletion receipts")
            jobs = payload.get("rebuild_jobs", {})
            index = payload.get("index", {})
            if (
                not isinstance(documents, dict)
                or not isinstance(chunks, list)
                or not isinstance(jobs, dict)
                or not isinstance(index, dict)
                or any(not isinstance(row, dict) for row in documents.values())
                or any(not isinstance(row, dict) for row in chunks)
                or any(not isinstance(row, dict) for row in jobs.values())
            ):
                raise DatasetSnapshotError("invalid dataset documents, chunks, jobs or index")
            try:
                state = _DatasetState(
                    dataset_id,
                    documents={key: _document_from_dict(row) for key, row in documents.items()},
                    chunks=[_dict_to_retrieved_chunk(row) for row in chunks],
                    index=index,
                    elt_deletions=deletions,
                    rebuild_jobs={key: _rebuild_job_from_dict(row) for key, row in jobs.items()},
                )
            except (TypeError, ValueError, OverflowError) as exc:
                raise DatasetSnapshotError("invalid dataset record") from exc
            _verify_record_owners(state)
            loaded[dataset_id] = state

        # Decode the entire generation before rebuilding any projection. If any
        # part is unreadable, no caller may publish a partial replacement.
        dirty = False
        for state in loaded.values():
            self._prepare_loaded_state(state)
            if state.index.pop("_persist_after_load", False):
                dirty = True
        self.datasets = loaded
        if dirty:
            self._persist_locked()

    def _persist_locked(self) -> None:
        datasets = {
            dataset_id: {
                "dataset_id": state.dataset_id,
                "documents": {
                    doc_id: doc.to_dict() for doc_id, doc in sorted(state.documents.items())
                },
                "chunks": [_chunk_to_dict(chunk) for chunk in state.chunks],
                "index": dict(state.index or {}),
                **({"elt_deletions": state.elt_deletions} if state.elt_deletions else {}),
                "rebuild_jobs": {
                    job_id: job.to_dict() for job_id, job in sorted(state.rebuild_jobs.items())
                },
            }
            for dataset_id, state in sorted(self.datasets.items())
        }
        try:
            write_dataset_snapshot(self.storage_path, datasets)
        except DatasetSnapshotCapacityError:
            raise
        except OSError as exc:
            raise DatasetSnapshotError(
                "dataset snapshot publication could not be confirmed"
            ) from exc
        self.lock.revision = self.lock.revision_now()
