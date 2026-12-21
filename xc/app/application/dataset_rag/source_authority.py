"""Bind source refresh to original host SQL authority, never caller metadata."""

from __future__ import annotations

import hashlib
import json
import logging
import math
from pathlib import Path
from typing import Any, cast

from app.application.dataset_rag.access_policy import (
    DATASET_WRITE_PERMISSION,
    _coerce_access_context,
    _has_dataset_permission,
)
from app.application.dataset_rag.models import DatasetAccessContext
from app.application.document_parsing.source_refresh import source_coordinates
from app.db.models.neuro_event_log import NeuroEventLog
from app.db.session import get_host_db
from app.utils.operational_errors import RECOVERABLE_ERRORS
from app.utils.time import utc_now_naive

AUTHORITY_KEY = "_source_refresh_authority"
AUTHORITY_EVENT = "observation.source_authorized"
logger = logging.getLogger(__name__)


def has_source_authority() -> bool:
    """Discovery reads the existing SQL grants without starting dataset writers."""
    with get_host_db() as db:
        return (
            db.query(NeuroEventLog.id)
            .filter(
                NeuroEventLog.event_type == AUTHORITY_EVENT,
                NeuroEventLog.source == "dataset_source_ingest",
                NeuroEventLog.side_effect == "source_authorized",
            )
            .first()
            is not None
        )


def _identity(*, storage_path: Path, dataset_id: str, tenant_id: str, metadata: dict) -> dict:
    coordinates = source_coordinates(metadata)
    return {
        "store_sha256": hashlib.sha256(str(storage_path.resolve()).encode()).hexdigest(),
        "dataset_id": dataset_id,
        "tenant_id": tenant_id,
        "source_sha256": hashlib.sha256(
            json.dumps(coordinates, ensure_ascii=False).encode()
        ).hexdigest(),
    }


def _current_access(
    actor_id: str, tenant_id: str, binding: dict, granted: frozenset[str]
) -> DatasetAccessContext | None:
    if not actor_id.isdigit() or not tenant_id.isdigit() or min(int(actor_id), int(tenant_id)) <= 0:
        return None
    from app.domain.shared_services.auth_service import get_auth_service
    from app.infrastructure.auth.agent_mod_scope import AgentModAuthorizationError, _bound_actor

    try:
        user = _bound_actor(
            {
                "user_id": actor_id,
                "tenant_id": tenant_id,
                "_actor_authorization": binding,
            }
        )
    except AgentModAuthorizationError:
        return None
    if str(user.tenant_id or "") != tenant_id:
        return None
    permissions = frozenset(get_auth_service().get_user_permissions(user)) & granted
    context = DatasetAccessContext(
        actor_id=actor_id,
        tenant_id=tenant_id,
        permissions=permissions,
        source_authorization=binding,
    )
    return context if _has_dataset_permission(context, DATASET_WRITE_PERMISSION) else None


def bind_source_authority(
    metadata: dict[str, Any],
    *,
    storage_path: Path,
    dataset_id: str,
    tenant_id: str,
    access_context: DatasetAccessContext | dict[str, Any] | None,
) -> None:
    """Record a server-fetched source at the authorized remote-import boundary."""
    metadata.pop(AUTHORITY_KEY, None)
    context = _coerce_access_context(access_context)
    if (
        source_coordinates(metadata) is None
        or context is None
        or context.mod_id
        or context.tenant_id != tenant_id
        or metadata.get("source_auto_refresh") is False
    ):
        return
    try:
        if (
            _current_access(
                context.actor_id, tenant_id, context.source_authorization, context.permissions
            )
            is None
        ):
            return
        identity = {
            **_identity(
                storage_path=storage_path,
                dataset_id=dataset_id,
                tenant_id=tenant_id,
                metadata=metadata,
            ),
            "actor_id": context.actor_id,
            "actor_authorization": context.source_authorization,
            "permissions": sorted(context.permissions),
        }
        payload = json.dumps(identity, sort_keys=True, ensure_ascii=False)
        digest = hashlib.sha256(payload.encode()).hexdigest()
        with get_host_db() as db:
            row = (
                db.query(NeuroEventLog)
                .filter(
                    NeuroEventLog.event_type == AUTHORITY_EVENT,
                    NeuroEventLog.source == "dataset_source_ingest",
                    NeuroEventLog.correlation_id == digest,
                    NeuroEventLog.payload == payload,
                    NeuroEventLog.side_effect == "source_authorized",
                )
                .first()
            )
            if row is None:
                row = NeuroEventLog(
                    created_at=utc_now_naive(),
                    event_type=AUTHORITY_EVENT,
                    domain="environment",
                    source="dataset_source_ingest",
                    correlation_id=digest,
                    payload=payload,
                    side_effect="source_authorized",
                )
                db.add(row)
                db.flush()
            event_id = row.id
        metadata[AUTHORITY_KEY] = event_id
    except RECOVERABLE_ERRORS:
        # This optional observation must not turn a completed ingestion into a retry.
        logger.warning("source authority unavailable; automatic refresh remains blocked")


def retain_source_authority(
    metadata: dict,
    *,
    storage_path: Path,
    dataset_id: str,
    tenant_id: str,
    access_context: DatasetAccessContext | dict[str, Any] | None,
) -> None:
    """An inline document can retain an existing grant, never mint one from coordinates."""
    context = _coerce_access_context(access_context)
    if context is None or not context.source_authorization or context.mod_id:
        metadata.pop(AUTHORITY_KEY, None)
        return
    try:
        access = source_access(
            {"metadata": metadata, "tenant_id": tenant_id},
            storage_path=storage_path,
            dataset_id=dataset_id,
        )
        if (
            access is None
            or access.actor_id != context.actor_id
            or (
                _current_access(
                    context.actor_id, tenant_id, context.source_authorization, context.permissions
                )
                is None
            )
        ):
            metadata.pop(AUTHORITY_KEY, None)
    except RECOVERABLE_ERRORS:
        metadata.pop(AUTHORITY_KEY, None)


def source_access(
    snapshot: dict,
    *,
    storage_path: Path,
    dataset_id: str,
) -> DatasetAccessContext | None:
    """Resolve the SQL proof and current permission without trusting the document's claims."""
    metadata = snapshot.get("metadata") or {}
    event_id = metadata.get(AUTHORITY_KEY)
    if (
        type(event_id) is not int
        or event_id <= 0
        or source_coordinates(metadata) is None
        or metadata.get("source_auto_refresh") is False
    ):
        return None
    expected = _identity(
        storage_path=storage_path,
        dataset_id=dataset_id,
        tenant_id=str(snapshot.get("tenant_id") or ""),
        metadata=metadata,
    )
    with get_host_db() as db:
        row = db.get(NeuroEventLog, event_id)
        if row is None or (row.event_type, row.source, row.side_effect) != (
            AUTHORITY_EVENT,
            "dataset_source_ingest",
            "source_authorized",
        ):
            return None
        try:
            original = json.loads(row.payload)
        except RecursionError as exc:
            # Treat an unreadable grant like other malformed authorization JSON.
            raise ValueError("source authority payload exceeds JSON nesting limit") from exc
    if not isinstance(original, dict) or any(original.get(k) != v for k, v in expected.items()):
        return None
    binding = original.get("actor_authorization")
    granted = original.get("permissions")
    if not isinstance(binding, dict) or not isinstance(granted, list):
        return None
    return _current_access(
        str(original.get("actor_id") or ""), expected["tenant_id"], binding, frozenset(granted)
    )


import copy
import time
import uuid
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from sqlalchemy import text

from app.application.dataset_rag.document_acl import (
    ACL_METADATA_KEY,
    document_acl,
    document_visible_to,
)
from app.application.dataset_rag.models import _source_synced_at
from app.infrastructure.document_parsing.request_budget import source_request_budget

MODULE = "observation.source_sync"


class _InvalidSourceLease(ValueError):
    """A single SQL checkpoint cannot safely authorize a refresh."""


def _lease_object(pairs: list[tuple[str, Any]]) -> dict:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise _InvalidSourceLease("duplicate source lease key")
    return fields


def _lease_state(raw: str) -> dict:
    try:
        state = json.loads(raw, object_pairs_hook=_lease_object)
        if not isinstance(state, dict):
            raise _InvalidSourceLease("invalid source lease object")
        for field in ("lease_until", "next_attempt_at", "last_attempt_at", "last_success_at"):
            value = state.get(field, 0)
            if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
                raise _InvalidSourceLease("invalid source lease time")
        failures = state.get("failed_attempts", 0)
        if type(failures) is not int or failures < 0 or not math.isfinite(failures):
            raise _InvalidSourceLease("invalid source lease counter")
    except (ValueError, OverflowError, RecursionError) as exc:
        raise _InvalidSourceLease("unreadable source lease") from exc
    return state


def _claim(snapshot: dict) -> tuple[dict, dict] | None:
    key = {
        "m": MODULE,
        "t": str(snapshot["tenant_id"]),
        "id": f"{snapshot['metadata'][AUTHORITY_KEY]}:{snapshot['document_id']}",
    }
    now = time.time()
    with get_host_db() as db:
        db.execute(
            text(
                "INSERT INTO task_lifecycle_records(module,tenant_id,task_id,body_json) "
                "VALUES (:m,:t,:id,'{}') ON CONFLICT(module,tenant_id,task_id) DO NOTHING"
            ),
            key,
        )
        previous = db.execute(
            text(
                "SELECT body_json FROM task_lifecycle_records "
                "WHERE module=:m AND tenant_id=:t AND task_id=:id"
            ),
            key,
        ).scalar_one()
        state = _lease_state(previous)
        if max(state.get("lease_until", 0), state.get("next_attempt_at", 0)) > now:
            return None
        state.update(token=uuid.uuid4().hex, lease_until=now + 120, last_attempt_at=now)
        key["body"] = json.dumps(state, sort_keys=True)
        updated = db.execute(
            text(
                "UPDATE task_lifecycle_records SET body_json=:body "
                "WHERE module=:m AND tenant_id=:t AND task_id=:id AND body_json=:previous "
                "RETURNING task_id"
            ),
            {**key, "previous": previous},
        ).first()
        return (key, state) if updated is not None else None


def _finish(key: dict, state: dict, result: dict, *, hours: float) -> None:
    success = result.get("success") is True
    attempts = 0 if success else int(state.get("failed_attempts") or 0) + 1
    now = time.time()
    state.update(
        lease_until=0,
        failed_attempts=attempts,
        next_attempt_at=now
        + (hours * 3600 if success else min(300 * 2 ** min(attempts - 1, 7), 86400)),
        last_status="observed" if success else "unknown",
        last_error="" if success else str(result.get("error_code") or "source_unavailable"),
    )
    if success:
        state["last_success_at"] = now
    with get_host_db() as db:
        db.execute(
            text(
                "UPDATE task_lifecycle_records SET body_json=:next "
                "WHERE module=:m AND tenant_id=:t AND task_id=:id AND body_json=:body"
            ),
            {**key, "next": json.dumps(state, sort_keys=True)},
        )


def _lease_valid(key: dict) -> bool:
    with get_host_db() as db:
        return (
            db.execute(
                text(
                    "SELECT task_id FROM task_lifecycle_records "
                    "WHERE module=:m AND tenant_id=:t AND task_id=:id AND body_json=:body"
                ),
                key,
            ).first()
            is not None
            and float(json.loads(key["body"])["lease_until"]) > time.time()
        )


def refresh_authorized_sources(
    service: Any,
    *,
    max_age_hours: float,
    limit_per_dataset: int,
    total_limit: int = 50,
    stopped: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    stopped = stopped or (lambda: False)
    cutoff = datetime.now(UTC) - timedelta(hours=max_age_hours)
    with service._repository.lock:
        latest: dict[tuple[str, str, str], dict[str, Any]] = {}
        for dataset_id, collection in service._repository.datasets.items():
            for document in collection.documents.values():
                if source_coordinates(document.metadata) is None:
                    continue
                source_key = (dataset_id, document.tenant_id, document.source)
                previous = latest.get(source_key)
                if previous is None or (document.version, document.document_id) > (
                    previous["version"],
                    previous["document_id"],
                ):
                    latest[source_key] = copy.deepcopy(document.to_dict())
        snapshots = [(identity[0], document) for identity, document in latest.items()]
    totals = dict.fromkeys(
        ("processed", "changed", "unchanged", "failed", "fresh", "blocked", "deferred"), 0
    )
    processed: Counter[str] = Counter()
    for dataset_id, snapshot in sorted(
        snapshots,
        key=lambda item: (
            str((item[1].get("metadata") or {}).get("last_source_sync_at") or ""),
            item[0],
            item[1]["document_id"],
        ),
    ):
        if stopped() or totals["processed"] >= max(1, min(total_limit, 50)):
            break
        metadata = snapshot["metadata"]
        if metadata.get("source_auto_refresh") is False:
            continue
        synced = _source_synced_at(metadata)
        if synced is not None and synced >= cutoff:
            totals["fresh"] += 1
            continue
        if processed[dataset_id] >= max(1, min(limit_per_dataset, 50)):
            continue
        try:
            access = source_access(
                snapshot, storage_path=service._repository.storage_path, dataset_id=dataset_id
            )
        except RECOVERABLE_ERRORS:
            totals["blocked"] += 1
            continue
        if access is None or not document_visible_to(metadata, access):
            totals["blocked"] += 1
            continue
        try:
            claim = _claim(snapshot)
        except _InvalidSourceLease:
            # Preserve unknown effects and let the next authorized source use the budget.
            totals["blocked"] += 1
            continue
        if claim is None:
            totals["deferred"] += 1
            continue
        key, state = claim
        try:
            with source_request_budget(
                seconds=20, stopped=stopped, write_allowed=lambda: _lease_valid(key)
            ):
                outcome = service.refresh_document(
                    dataset_id,
                    snapshot["document_id"],
                    tenant_id=access.tenant_id,
                    access_context=access,
                    automatic=True,
                )
        except RECOVERABLE_ERRORS as exc:
            outcome = {"success": False, "error_code": type(exc).__name__}
        _finish(key, state, outcome, hours=max_age_hours)
        processed[dataset_id] += 1
        totals["processed"] += 1
        if outcome.get("success") is not True:
            totals["failed"] += 1
        else:
            totals["changed" if outcome.get("changed") else "unchanged"] += 1
    return {
        **totals,
        "datasets": len(processed),
        "max_age_hours": max_age_hours,
        "status": "blocked" if totals["blocked"] else "error" if totals["failed"] else "ok",
    }


def rollback_document_version_impl(
    service: Any,
    *,
    dataset_id: str,
    source: str,
    target_version: str | int,
    tenant_id: str = "",
    metadata: dict[str, Any] | None = None,
    access_context: Any = None,
) -> dict[str, Any]:
    from app.application.dataset_rag.document_lifecycle import (
        DATASET_WRITE_PERMISSION,
        _clean_key,
        _document_text_locked,
        _resolve_document_for_version,
        _resolve_document_version,
        _resolve_tenant_for_access,
        _utc_now_iso,
    )

    dataset_key = _clean_key(dataset_id, default="default")
    source_label = source.strip()
    tenant_key, denied = _resolve_tenant_for_access(
        access_context,
        tenant_id,
        required_permission=DATASET_WRITE_PERMISSION,
        default_without_context="default",
        dataset_id=dataset_key,
    )
    if denied is not None:
        return denied

    def rollback_snapshot(state: Any, version: str | int) -> tuple[dict, tuple] | None:
        target = _resolve_document_for_version(
            state, source=source_label, tenant_id=tenant_key, version=version
        )
        if (
            target is None
            or target.disabled_chunk_keys
            or not document_visible_to(target.metadata, access_context)
        ):
            return None
        chunks = [
            chunk
            for chunk in state.chunks
            if (chunk.metadata or {}).get("document_id") == target.document_id
        ]
        acl = document_acl(target.metadata)
        # Rechunking a mixed-ACL version can copy restricted text into a public
        # chunk. Require matching original ACLs before reading any of its text.
        if (
            not chunks
            or len(chunks) != target.chunk_count
            or any(
                chunk.metadata.get("tenant_id") != tenant_key
                or chunk.metadata.get("document_version") != target.version
                or not document_visible_to(chunk.metadata, access_context)
                or document_acl(chunk.metadata) != acl
                for chunk in chunks
            )
        ):
            return None
        return copy.deepcopy(target.to_dict()), tuple(
            (chunk.char_start, chunk.char_end, chunk.text) for chunk in chunks
        )

    with service._repository.lock:
        state = service._repository.datasets.get(dataset_key)
        if state is None:
            return {"success": False, "dataset_id": dataset_key, "message": "dataset not found"}
        original = rollback_snapshot(state, target_version)
        if original is None:
            return {
                "success": False,
                "dataset_id": dataset_key,
                "source": source_label,
                "tenant_id": tenant_key,
                "message": "document version not found",
                "target_version": str(target_version),
            }
        target_doc = original[0]
        try:
            rollback_text = _document_text_locked(state, target_doc["document_id"])
        except ValueError:
            return {"success": False, "error_code": "dataset_version_text_integrity_unavailable"}
        supplied_metadata = dict(metadata or {})
        if ACL_METADATA_KEY in supplied_metadata and (
            supplied_metadata.pop(ACL_METADATA_KEY) != target_doc["metadata"].get(ACL_METADATA_KEY)
        ):
            return {"success": False, "error_code": "dataset_rollback_acl_conflict"}
        rollback_metadata = {
            **target_doc["metadata"],
            **supplied_metadata,
            # Preserve the actual fixed-window rollback operation, not caller overrides.
            "chunk_strategy": "fixed",
            "chunk_size": 500,
            "chunk_overlap": 50,
            "rollback": True,
            "rollback_from_version": target_doc["version"],
            "rollback_from_document_id": target_doc["document_id"],
            "rollback_at": _utc_now_iso(),
        }
        initial_version = (
            _resolve_document_version(
                state, source=source_label, tenant_id=tenant_key, requested=None
            )
            - 1
        )

    def guard_original_version() -> None:
        # Called under ingest's authoritative writer lock after any intervening edit.
        state = service._repository.datasets.get(dataset_key)
        if state is None or rollback_snapshot(state, target_doc["version"]) != original:
            raise ValueError("rollback target changed or became unavailable")

    result = service.ingest_document(
        dataset_id=dataset_key,
        source=source_label,
        text=rollback_text,
        tenant_id=tenant_key,
        metadata=rollback_metadata,
        chunk_strategy="fixed",
        chunk_size=500,
        chunk_overlap=50,
        # An explicit rollback must restore this source, not reuse a different document.
        allow_duplicate=True,
        access_context=access_context,
        expected_source_version=initial_version,
        expected_content_hash=target_doc["metadata"]["document_content_hash"],
        source_write_guard=guard_original_version,
    )
    if result.get("success"):
        result["rolled_back_from"] = target_doc
    return cast("dict[str, Any]", result)


def diff_versions_impl(
    self: Any,
    *,
    dataset_id: str,
    source: str,
    from_version: str | int,
    to_version: str | int = "latest",
    tenant_id: str = "",
    access_context: DatasetAccessContext | dict[str, Any] | None = None,
) -> dict[str, Any]:
    from app.application.dataset_rag.document_lifecycle import (
        DATASET_READ_PERMISSION,
        _clean_key,
        _document_text_locked,
        _resolve_document_for_version,
        _resolve_tenant_for_access,
        document_read_filter,
    )

    dataset_key = _clean_key(dataset_id, default="default")
    source_label = source.strip()
    tenant_key, denied = _resolve_tenant_for_access(
        access_context,
        tenant_id,
        required_permission=DATASET_READ_PERMISSION,
        default_without_context="default",
        dataset_id=dataset_key,
    )
    if denied is not None:
        return denied
    visible = document_read_filter(dataset_key, access_context)
    with self._repository.lock:
        state = self._repository.datasets.get(dataset_key)
        if state is None:
            return {"success": False, "dataset_id": dataset_key, "message": "dataset not found"}
        from_doc = _resolve_document_for_version(
            state, source=source_label, tenant_id=tenant_key, version=from_version
        )
        to_doc = _resolve_document_for_version(
            state, source=source_label, tenant_id=tenant_key, version=to_version
        )
        if (
            from_doc is None
            or to_doc is None
            or not visible(from_doc.metadata)
            or not visible(to_doc.metadata)
        ):
            return {
                "success": False,
                "dataset_id": dataset_key,
                "source": source_label,
                "tenant_id": tenant_key,
                "message": "document version not found",
                "from_version": str(from_version),
                "to_version": str(to_version),
            }
        if any(
            not visible(chunk.metadata)
            for chunk in state.chunks
            if (chunk.metadata or {}).get("document_id")
            in {from_doc.document_id, to_doc.document_id}
        ):
            return {"success": False, "message": "document version not found"}
        try:
            from_text = _document_text_locked(state, from_doc.document_id)
            to_text = _document_text_locked(state, to_doc.document_id)
        except ValueError:
            return {"success": False, "error_code": "dataset_version_text_integrity_unavailable"}
    return build_document_version_diff(
        dataset_key, source_label, tenant_key, from_doc, to_doc, from_text, to_text
    )


def build_document_version_diff(
    dataset_key: str,
    source_label: str,
    tenant_key: str,
    from_doc: Any,
    to_doc: Any,
    from_text: str,
    to_text: str,
) -> dict[str, Any]:
    from difflib import unified_diff

    from_lines = from_text.splitlines() or ([from_text] if from_text else [])
    to_lines = to_text.splitlines() or ([to_text] if to_text else [])
    diff_lines = list(
        unified_diff(
            from_lines,
            to_lines,
            fromfile=f"{source_label}@{from_doc.version_label}",
            tofile=f"{source_label}@{to_doc.version_label}",
            lineterm="",
        )
    )
    added = [
        line[1:] for line in diff_lines if line.startswith("+") and (not line.startswith("+++"))
    ]
    removed = [
        line[1:] for line in diff_lines if line.startswith("-") and (not line.startswith("---"))
    ]
    return {
        "success": True,
        "dataset_id": dataset_key,
        "source": source_label,
        "tenant_id": tenant_key,
        "from_document": from_doc.to_dict(),
        "to_document": to_doc.to_dict(),
        "from_version": from_doc.version,
        "to_version": to_doc.version,
        "changed": from_text != to_text,
        "added_lines": added,
        "removed_lines": removed,
        "diff": diff_lines,
    }
