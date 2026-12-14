"""Shared types for durable Agent task execution repositories."""

from __future__ import annotations

import copy
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal, Protocol, cast

from app.application.agent_orchestrator.run_models import AgentRun
from app.application.agent_orchestrator.task_context import task_id_of_run
from app.application.agent_orchestrator.task_models import tenant_id_of_run
from app.domain.task_lifecycle.machine import TaskState

if TYPE_CHECKING:
    from sqlalchemy import Table

ExecutionState = TaskState | Literal["claimed", "completed"]


def can_park_unclaimed_execution(row: Any) -> bool:
    from app.domain.task_lifecycle.adapters import LEASED_STATES, execution_transition_allowed

    return bool(
        row is not None
        and row.state not in LEASED_STATES
        and not row.lease_owner
        and not row.lease_expires_at
        and execution_transition_allowed(row.state, "paused")
    )


def resumed_execution_state(run: AgentRun) -> str:
    """Restore the queue wait without granting approval or consuming an answer."""
    if run.status != "waiting_user":
        return run.status
    from app.application.agent_orchestrator.run_state_dimensions import (
        run_requires_input,
        run_state_dimensions,
    )
    from app.domain.task_lifecycle.results import execution_result_wait_reason

    if run_state_dimensions(run)["approval_status"] == "pending":
        return "waiting_approval"
    outputs = [
        run.final_output,
        run.final_output.get("xiaox_result"),
        *(step.output for step in run.steps if step.status == "waiting_user"),
    ]
    if any(
        isinstance(output, dict) and execution_result_wait_reason(output) == "authorization"
        for output in outputs
    ):
        return "waiting_auth"
    # Keep legacy, unclassified gates on the existing approval path.
    return "waiting_input" if run_requires_input(run) else "waiting_approval"


def dispatched_run_state(run: AgentRun) -> tuple[str, str]:
    """Project the persisted run receipt when its worker yields execution."""
    from app.application.agent_orchestrator.result_verification import verified_step_output
    from app.domain.task_lifecycle.adapters import LegacyTransitionError, canonicalize
    from app.domain.task_lifecycle.results import (
        execution_result_outcome_unknown,
        execution_result_pending_state,
    )

    recovery = run.metadata.get("recovery")
    receipt = {
        "final_output": run.final_output,
        "outputs": [verified_step_output(run, step) for step in run.steps if step.output],
    }
    pending = execution_result_pending_state(receipt)
    if (
        isinstance(recovery, dict) and recovery.get("state") == "manual_reconciliation_required"
    ) or execution_result_outcome_unknown(receipt, include_execution=True):
        return "unknown", "needs_verification"
    if pending in {"waiting_input", "waiting_auth", "waiting_approval", "paused", "blocked"}:
        # A prior approval/input wait cannot resurrect a cancelled or rejected run.
        return (run.status if run.status in {"cancelled", "rejected"} else pending), ""
    if pending:
        return "unknown", "worker_incomplete_state"
    if run.status == "waiting_user":
        waiting = next((step for step in run.steps if step.status == "waiting_user"), None)
        if waiting is None or waiting.tool_id == "clarify":
            return "waiting_input", ""
        return "waiting_approval", ""
    try:
        state = canonicalize("agent", run.status)
    except LegacyTransitionError:
        return "unknown", "worker_incomplete_state"
    if state in {"created", "queued", "running"}:
        # A worker returning is not a completion receipt for the work it accepted.
        return "unknown", "worker_incomplete_state"
    return state, "needs_verification" if state == "unknown" else ""


def xiaox_queue_outcome(result: dict[str, Any]) -> tuple[str, str]:
    """Project the original Xiaox receipt onto the existing SQL queue contract.

    A stopped worker is not evidence of failure, approval, or completion.
    Preserve known waits and fence unresolved outcomes against automatic replay.
    """
    from app.domain.task_lifecycle.results import (
        execution_result_outcome_unknown,
        execution_result_pending_state,
    )

    state = str(result.get("execution_state") or "").strip()
    if state in {"unknown", "partial"} or execution_result_outcome_unknown(
        result, include_execution=True
    ):
        return "unknown", "needs_verification"
    if state in {"cancelled", "rejected"}:
        return state, ""
    if state == "completed":
        # Like the graph executor, read the original nested execution envelopes.
        # A contradictory completion is not a new approval or retry permission.
        if result.get("ok") is True and not execution_result_pending_state(result):
            return "succeeded", ""
        return "unknown", "needs_verification"
    if state in {"paused", "blocked", "waiting_input", "waiting_auth", "waiting_approval"}:
        return state, str(result.get("error_code") or "")
    if state == "waiting_user":
        if result.get("requires_token") is True:
            return "waiting_auth", ""
        if result.get("needs_user_input") is True:
            return "waiting_input", ""
        return "waiting_approval", ""
    if state == "running":
        # Preserve the existing unleased child-continuation queue marker.
        # A dedicated child-wait state requires coordinated lifecycle migration.
        return "waiting_approval", ""
    if state == "failed":
        return "failed", str(result.get("error_code") or "xiaox_request_failed")
    return "unknown", "needs_verification"


def cross_module_queue_outcome(run: AgentRun, receipt: dict[str, Any]) -> tuple[str, str]:
    """Use the same settlement rules for HTTP-driven and background cross-module runs.

    A verified import with reported row anomalies is still a completed execution;
    the business verification status remains separate from the queue lifecycle.
    """
    from app.domain.task_lifecycle.results import (
        execution_result_outcome_unknown,
        execution_result_pending_state,
    )

    if (
        execution_result_outcome_unknown(receipt, include_execution=True)
        or execution_result_pending_state(receipt)
        or receipt.get("workflow_executed") is not True
    ):
        return "unknown", "needs_verification"
    if receipt.get("success") is True and run.status == "completed":
        return "succeeded", ""
    if receipt.get("success") is False:
        context = run.metadata.get("runtime_context")
        checkpoint = context.get("cross_module_checkpoint") if isinstance(context, dict) else None
        if run.status == "rejected" or not isinstance(checkpoint, dict):
            return "failed", "approval_rejected"
        if run.status == "failed":
            return "failed", "cross_module_failed"
    return "unknown", "needs_verification"


def same_execution_run(run: AgentRun | None, execution: Any) -> bool:
    return run is not None and (
        run.run_id,
        run.user_id,
        tenant_id_of_run(run),
        task_id_of_run(run),
    ) == (
        execution.run_id,
        execution.user_id,
        str(execution.tenant_id or ""),
        execution.task_id,
    )


class ExecutionControlConflict(ValueError):
    """A scoped command conflicts with the original execution receipt."""


class ExecutionIdentityConflict(ExecutionControlConflict):
    """The stored queue row cannot be controlled by this run."""


def require_execution_identity(run: AgentRun, row: Any) -> None:
    if row is not None and not same_execution_run(run, row):
        raise ExecutionIdentityConflict("执行回执与原任务身份不一致，请核对原任务")


def cancellation_preserves_unknown(row: Any) -> bool:
    from app.domain.task_lifecycle.adapters import (
        canonical_execution_state,
        execution_transition_allowed,
    )

    state = canonical_execution_state(row.state)
    if state == "unknown":
        return True
    if not execution_transition_allowed(state, "cancelled"):
        raise ExecutionControlConflict("已有执行回执不允许取消，请核对原任务")
    return False


def _approval_timeout_run(
    run: AgentRun | None, execution: Any, *, current: str, requested_at: str
) -> AgentRun | None:
    """Bind the queue's actual timeout to its original run without changing execution."""
    if (
        not same_execution_run(run, execution)
        or run is None
        or run.status != "waiting_user"
        or run.metadata.get("runtime_type") == "xiaox"
    ):
        return None
    from app.application.agent_orchestrator.run_state_dimensions import run_state_dimensions

    if run_state_dimensions(run)["approval_status"] != "pending":
        return None
    updated = copy.deepcopy(run)
    updated.metadata["approval_timeout"] = {
        "auto_approved": False,
        "at": current,
        "requested_at": requested_at,
        "task_id": execution.task_id,
        "run_id": execution.run_id,
        "execution_count": int(execution.execution_count or 0),
        "step_ids": [step.step_id for step in run.steps if step.status == "waiting_user"],
    }
    updated.add_event(
        "approval.timed_out",
        "审批已超时，原步骤未自动执行",
        dict(updated.metadata["approval_timeout"]),
    )
    return updated


def _parse_timestamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def approval_request_time(body: dict[str, Any], updated_at: str | None = None) -> str:
    """Only a missing legacy value can use the original queue row's timestamp."""
    stored = body.get("approval_requested_at")
    if stored is None or stored == "":
        return updated_at or ""
    # Values of the wrong JSON type must never become a usable timestamp.
    return stored if isinstance(stored, str) else ""


def approval_deadline_elapsed(
    requested_at: str, current: str, timeout_seconds: float, *, expiry_scan: bool = False
) -> bool:
    """A sweep may leave an unreadable request pending; a decision needs its original time."""
    from app.domain.task_lifecycle.control import TaskLifecycleError

    observed = _parse_timestamp(current)
    try:
        started = _parse_timestamp(requested_at)
    except ValueError as exc:
        if expiry_scan:
            return False
        raise TaskLifecycleError("审批申请时间无效，需核对原始记录") from exc
    return (observed - started).total_seconds() >= timeout_seconds


def _deadline(now: str, seconds: float) -> str:
    return (_parse_timestamp(now) + timedelta(seconds=max(1.0, float(seconds)))).isoformat()


@dataclass
class AgentTaskExecution:
    run_id: str
    task_id: str
    user_id: str
    tenant_id: str = ""
    state: ExecutionState = "queued"
    priority: int = 100
    available_at: str = ""
    lease_owner: str = ""
    lease_expires_at: str = ""
    heartbeat_at: str = ""
    execution_count: int = 0
    recovery_count: int = 0
    requested_by: str = ""
    last_error_code: str = ""
    created_at: str = ""
    updated_at: str = ""
    finished_at: str = ""

    def to_dict(self) -> dict[str, str | int]:
        return {
            "run_id": self.run_id,
            "task_id": self.task_id,
            "user_id": self.user_id,
            "tenant_id": self.tenant_id,
            "state": self.state,
            "priority": self.priority,
            "available_at": self.available_at,
            "lease_owner": self.lease_owner,
            "lease_expires_at": self.lease_expires_at,
            "heartbeat_at": self.heartbeat_at,
            "execution_count": self.execution_count,
            "recovery_count": self.recovery_count,
            "requested_by": self.requested_by,
            "last_error_code": self.last_error_code,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "finished_at": self.finished_at,
        }


class TaskExecutionRepository(Protocol):
    def enqueue(
        self,
        run: AgentRun,
        *,
        requested_by: str = "",
        priority: int = 100,
    ) -> AgentTaskExecution: ...

    def enqueue_waiting_approval(
        self,
        run: AgentRun,
        *,
        requested_by: str = "",
        priority: int = 100,
        approver: str = "",
    ) -> AgentTaskExecution: ...

    def get(self, run_id: str) -> AgentTaskExecution | None: ...

    def list_for_run_ids(self, run_ids: list[str]) -> dict[str, AgentTaskExecution]: ...

    def claim(
        self,
        owner_id: str,
        *,
        lease_seconds: float,
        now: str | None = None,
        run_id: str | None = None,
        tenant_id: str | None = None,
    ) -> AgentTaskExecution | None: ...

    def heartbeat(
        self,
        run_id: str,
        owner_id: str,
        *,
        execution_count: int,
        lease_seconds: float,
        now: str | None = None,
    ) -> bool: ...

    def finish(
        self,
        run_id: str,
        owner_id: str,
        state: str,
        *,
        execution_count: int,
        error_code: str = "",
    ) -> AgentTaskExecution | None: ...

    def mark_open_effect(
        self,
        run_id: str,
        effect_id: str = "dispatch",
        *,
        owner_id: str,
        execution_count: int,
    ) -> bool: ...

    def transition(
        self,
        run_id: str,
        state: str,
        *,
        error_code: str = "",
        expected_run: AgentRun | None = None,
    ) -> AgentTaskExecution | None: ...

    def lifecycle(self, run_id: str) -> dict[str, object]: ...

    def clear(self) -> None: ...


def record_to_execution(record: Any) -> AgentTaskExecution:
    from app.domain.task_lifecycle.adapters import canonical_execution_state

    return AgentTaskExecution(
        run_id=str(record.run_id),
        task_id=str(record.task_id),
        user_id=str(record.user_id),
        tenant_id=str(record.tenant_id or ""),
        state=cast(ExecutionState, canonical_execution_state(str(record.state))),
        priority=int(record.priority if record.priority is not None else 100),
        available_at=str(record.available_at or ""),
        lease_owner=str(record.lease_owner or ""),
        lease_expires_at=str(record.lease_expires_at or ""),
        heartbeat_at=str(record.heartbeat_at or ""),
        execution_count=int(record.execution_count or 0),
        recovery_count=int(record.recovery_count or 0),
        requested_by=str(record.requested_by or ""),
        last_error_code=str(record.last_error_code or ""),
        created_at=str(record.created_at or ""),
        updated_at=str(record.updated_at or ""),
        finished_at=str(record.finished_at or ""),
    )


def _execution_schema_tables() -> tuple[Table, ...]:
    from app.db.models.agent import AgentTaskExecutionRecord
    from app.db.models.task_lifecycle import TaskLifecycleIdempotency, TaskLifecycleRecord

    return (
        cast("Table", AgentTaskExecutionRecord.__table__),
        cast("Table", TaskLifecycleRecord.__table__),
        cast("Table", TaskLifecycleIdempotency.__table__),
    )


def ensure_execution_schema(
    repo: Any, *, tables_for_repository: Callable[[], tuple[Table, ...]] = _execution_schema_tables
) -> None:
    if not repo._auto_create:
        return
    with repo._schema_lock:
        with repo._session_scope(read_only=True) as db:
            from sqlalchemy import Engine

            from app.db.bootstrap.orm_tables import _serialized_schema_bind
            from app.db.db_base import Base

            bind = db.get_bind()
            if repo._schema_ready and repo._schema_bind is bind:
                return
            tables = tables_for_repository()
            with _serialized_schema_bind(bind) as schema_bind:
                Base.metadata.create_all(bind=schema_bind, tables=tables, checkfirst=True)
            repo._schema_bind = bind
        # DDL on a caller-owned Connection can still be rolled back later.
        repo._schema_ready = isinstance(bind, Engine)


__all__ = [
    "AgentTaskExecution",
    "ExecutionState",
    "TaskExecutionRepository",
    "cross_module_queue_outcome",
    "dispatched_run_state",
    "ensure_execution_schema",
    "record_to_execution",
    "xiaox_queue_outcome",
]
