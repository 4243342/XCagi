"""Rebuildable projections of committed MemoryV2 records."""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from functools import wraps
from typing import Any, Concatenate, ParamSpec, TypeVar, cast

from app.application.ai_feature_isolation import memory_channel
from app.application.user_memory.protocols import MemoryOperation
from app.domain.employee.memory_scope import (
    MemoryScope,
    has_employee_run_source,
    is_employee_memory_owner,
)
from app.domain.user_memory.policy import (
    is_erp_bound_memory,
    is_recallable_memory,
    is_scoped_memory_owner,
    memory_statement,
)
from app.utils.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)
_Params = ParamSpec("_Params")
_Operation = TypeVar("_Operation", bound=MemoryOperation)


def project_after_commit(
    method: Callable[Concatenate[_Operation, str, _Params], dict[str, Any]],
) -> Callable[Concatenate[_Operation, str, _Params], dict[str, Any]]:
    """Run external indexing after the authority transaction has been released."""

    @wraps(method)
    def wrapped(
        self: _Operation, user_id: str, *args: _Params.args, **kwargs: _Params.kwargs
    ) -> dict[str, Any]:
        result = method(self, user_id, *args, **kwargs)
        retired_ids = result.pop("_retired_observation_ids", [])

        def list_records(owner: str) -> list[dict[str, Any]]:
            memory = self.access.get_memory(owner)
            return memory.memory_v2_records if memory is not None else []

        if result.get("success") and isinstance(result.get("memory"), dict):
            result["projection"] = sync_memory_projection(
                user_id, result["memory"], list_records=list_records
            )
        if retired_ids:
            result["retired_observation_projections"] = {
                source_id: sync_memory_projection(
                    user_id, {"memory_id": source_id}, list_records=list_records
                )
                for source_id in retired_ids
            }
        return result

    return wrapped


def _projection_signature(record: dict[str, Any] | None) -> tuple[Any, ...] | None:
    if record is None:
        return None
    return (
        int(record.get("revision") or 1),
        record.get("status"),
        record.get("eligible_for_planner"),
        record.get("source_policy"),
        memory_statement(record),
        record.get("memory_type"),
        record.get("key"),
    )


def employee_observation_metadata(
    owner: str, record: dict[str, Any], *, expired: bool = False
) -> dict[str, Any] | None:
    """Validate scoped live observations, or expired ones for authority retirement.

    Pending execution summaries remain observations, never confirmed facts.
    Recompute ownership from the authority evidence, not from vector metadata.
    """
    if (
        not is_employee_memory_owner(owner)
        or record.get("source") != "agent_observation"
        or record.get("memory_type") != "episodic"
        or record.get("status") not in {"pending", "active"}
        or record.get("source_policy") == "blocked"
        or not isinstance(record.get("value"), dict)
        or not isinstance(record["value"].get("statement"), str)
        or not record["value"]["statement"].strip()
    ):
        return None

    from app.application.user_memory_vector_app_service import _memory_vector_limits
    from app.domain.conversation.message_visibility import is_employee_memory

    # Replay may not refresh an expired observation's recall eligibility.
    timestamp = record.get("recorded_at_utc")
    if not isinstance(timestamp, str):
        return None
    try:
        recorded = datetime.fromisoformat(timestamp)
    except ValueError:
        return None
    ttl_days, _ = _memory_vector_limits()
    if recorded.tzinfo is None:
        return None
    outside_retention = recorded < datetime.now(UTC) - timedelta(days=ttl_days)
    if outside_retention != expired:
        return None
    evidence = record.get("evidence")
    if not isinstance(evidence, list):
        return None
    for item in evidence:
        if (
            not isinstance(item, dict)
            or item.get("kind") != "employee_execution_summary"
            or not is_employee_memory(item)
            or item.get("scope_version") != 2
            or item.get("memory_scope") not in {"user", "tenant"}
            or item.get("execution_status") not in {"completed", "failed"}
            or item.get("provenance_status") != "linked_run"
            or item.get("verified_business_result") is not False
            or not has_employee_run_source(item)
        ):
            continue
        scope = MemoryScope(
            employee_id=str(item.get("employee_id") or ""),
            tenant_id=item.get("tenant_id"),
            user_scoped=item["memory_scope"] == "user",
        )
        if scope.long_term_index(item.get("user_id")) == owner:
            return {key: value for key, value in item.items() if key != "kind"}
    return None


def sync_memory_projection(
    user_id: str,
    record: dict[str, Any],
    *,
    list_records: Callable[[str], list[dict[str, Any]]] | None = None,
) -> dict[str, str]:
    """Project a current authority snapshot, then verify it after external IO.

    A delayed callback identifies a source; its captured value is never authority.
    Retry one changed snapshot inline, then report remaining races for replay.
    Each authority read releases its transaction before touching either replica.
    """
    employee = is_employee_memory_owner(user_id)
    if not is_scoped_memory_owner(user_id) and not employee:
        return {"user_vector": "quarantined", "mem0": "quarantined"}
    from app.infrastructure.memory.mem0_backend import get_long_term_memory

    source_id = str(record.get("memory_id") or "")
    status = {"user_vector": "retry_required", "mem0": "retry_required"}
    try:
        if not source_id:
            raise ValueError("memory projection requires a source ID")
        if list_records is None:
            from app.domain.shared_services.user_memory_service import get_user_memory_service

            list_records = get_user_memory_service().list_memories

        def current_record() -> dict[str, Any] | None:
            return next(
                (row for row in list_records(user_id) if row.get("memory_id") == source_id),
                None,
            )

        current = current_record()
        for _ in range(2):
            status = _write_current_projection(user_id, source_id, current)
            latest = current_record()
            if _projection_signature(current) == _projection_signature(latest):
                break
            current = latest
        else:
            status = {
                name: "disabled" if value == "disabled" else "retry_required"
                for name, value in status.items()
            }
    except RECOVERABLE_ERRORS:
        logger.warning("memory authority could not verify projection", exc_info=True)
        status = {"user_vector": "retry_required", "mem0": "retry_required"}

    if employee:
        status["mem0"] = "disabled"
    if not employee and "retry_required" in status.values():
        # Replay both stores after a vector-only outage or an unverified write,
        # even if Mem0 previously cached this owner as synchronized.
        try:
            get_long_term_memory().invalidate_projection(user_id)
        except RECOVERABLE_ERRORS:
            logger.warning("memory projection replay could not be scheduled", exc_info=True)
    return status


def _write_current_projection(
    user_id: str, source_id: str, record: dict[str, Any] | None
) -> dict[str, str]:
    from app.application.user_memory_vector_app_service import (
        get_user_memory_vector_ingest_app_service,
    )
    from app.infrastructure.memory.mem0_backend import Mem0LongTermMemory, get_long_term_memory

    record = record or {}
    revision = int(record.get("revision") or 1)
    metadata = {
        "source_memory_id": source_id,
        "source_revision": revision,
        "source_owner_id": user_id,
        "source": "memory_v2",
        "memory_type": record.get("memory_type"),
        "key": record.get("key"),
    }
    if channel := memory_channel(record):
        metadata["ai_feature_channel"] = channel
    status: dict[str, str] = {}
    # ERP-bound claims have no trusted actor/source authorization at the
    # vector/Mem0 indexer. Remove replicas and use Persy's verified read path.
    employee = is_employee_memory_owner(user_id)
    if employee:
        observation = employee_observation_metadata(user_id, record)
        active = observation is not None
        if observation is not None:
            metadata = {
                **observation,
                **metadata,
                "source": observation["source"],
                "eligible_for_planner": False,
            }
    else:
        active = is_recallable_memory(record) and not is_erp_bound_memory(record)
    for name, provider in (
        ("user_vector", get_user_memory_vector_ingest_app_service),
        ("mem0", get_long_term_memory),
    ):
        try:
            if employee and name == "mem0":
                status[name] = "disabled"
                continue
            backend = provider()
            if name == "mem0" and not cast(Mem0LongTermMemory, backend).enabled:
                status[name] = "disabled"
                continue
            if active:
                written = backend.upsert_governed(
                    user_id=user_id,
                    source_memory_id=source_id,
                    revision=revision,
                    text=memory_statement(record),
                    metadata=metadata,
                )
                status[name] = "current" if written else "retry_required"
            else:
                removed = backend.forget_source(user_id=user_id, source_memory_id=source_id)
                status[name] = "removed" if removed >= 0 else "retry_required"
        except RECOVERABLE_ERRORS:
            logger.warning("memory projection %s requires retry", name, exc_info=True)
            status[name] = "retry_required"
    return status


def rebuild_memory_projections(user_id: str, *, memory_service: Any = None) -> dict[str, int]:
    """Replay current authority after a model/collection change or an indexing outage."""
    if not is_scoped_memory_owner(user_id) and not is_employee_memory_owner(user_id):
        return {"total": 0, "current": 0, "retry_required": 0}
    from app.domain.shared_services.user_memory_service import get_user_memory_service

    service = memory_service or get_user_memory_service()
    # Tombstones must also be replayed: a prior delete may have committed while
    # an external store was unavailable.
    records = service.list_memories(user_id)
    failed = 0
    for record in records:
        status = sync_memory_projection(user_id, record, list_records=service.list_memories)
        failed += int("retry_required" in status.values())
    return {"total": len(records), "current": len(records) - failed, "retry_required": failed}
