"""Durable task-center API routes separated from Agent run execution routes."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
import time
from concurrent.futures import Future, wait
from dataclasses import asdict, replace
from typing import Any, Callable, Generic, Literal, TypeVar, cast

from anyio import Event
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.application.agent_orchestrator import AgentOrchestrator, get_agent_run_repository
from app.application.agent_orchestrator.cross_module_chain import (
    create_cross_module_task as create_unified_task,
)
from app.application.agent_orchestrator.cross_module_chain import (
    project_rejected_approval,
)
from app.application.agent_orchestrator.run_control import run_operation_lock
from app.application.agent_orchestrator.run_models import utc_now_iso
from app.application.agent_orchestrator.run_repository import AgentRunRepository
from app.application.agent_orchestrator.run_state_dimensions import (
    STATE_DIMENSION_FIELDS,
    run_requires_input,
    run_state_dimensions,
)
from app.application.agent_orchestrator.task_context import task_context_of
from app.application.agent_orchestrator.task_dispatcher import get_agent_task_dispatcher
from app.application.agent_orchestrator.task_execution_models import TaskExecutionRepository
from app.application.agent_orchestrator.task_execution_repository import (
    get_task_execution_repository,
)
from app.application.agent_orchestrator.task_models import (
    mod_id_of_run,
    task_from_run,
    tenant_id_of_run,
)
from app.application.agent_orchestrator.task_progress import task_progress_snapshot
from app.application.agent_orchestrator.unified_task import (
    UnifiedTaskConflictError,
    UnifiedTaskError,
    task_capabilities,
)
from app.application.agent_orchestrator.worker_repository import task_state_snapshot
from app.application.enterprise_cognition.service import (
    cognition_result_verified,
    get_cognition_service,
)
from app.domain.enterprise_cognition.contracts import CognitionRequest
from app.domain.enterprise_cognition.goals import GoalDispatchReceiptError
from app.domain.task_lifecycle.adapters import AGENT_TERMINAL_STATES
from app.fastapi_routes.domains.agent.cron_handoff import admitted_task_body
from app.fastapi_routes.domains.agent.route_support import (
    authenticated_runtime_context,
    execution_for_run,
    execution_stop_state,
    internal_error_response,
    project_execution_failure,
    public_run_dict,
    require_host_for_task_write,
    run_owned_by,
    run_response,
    scoped_tasks,
    success,
    task_scope_matches,
)
from app.http.resumable_sse import ResumableEventStream
from app.infrastructure.auth.agent_mod_scope import AgentModAuthorizationError
from app.infrastructure.auth.agent_principal import AgentPrincipal, require_agent_principal
from app.infrastructure.auth.agent_stream import StreamAuthorizer, require_stream_authorizer
from app.utils.json_safe import json_safe
from app.utils.operational_errors import RECOVERABLE_ERRORS

_COGNITION_ERRORS: tuple[type[Exception], ...] = (GoalDispatchReceiptError, *RECOVERABLE_ERRORS)
logger = logging.getLogger(__name__)
router = APIRouter(tags=["agent"], dependencies=[Depends(require_host_for_task_write)])

# 运行写入时会同步建任务记录，这里只需要为历史运行补建一次。
# 前端每秒轮询列表，若每次都扫描近期载荷会持续占用整核。
_BACKFILL_TTL_SECONDS = 60.0
_STREAM_INTERVAL_SECONDS = 1.0
_STREAM_HEARTBEAT_SECONDS = 5.0
_SNAPSHOT_TTL_SECONDS = 3.0
_TaskCacheKey = tuple[object, object, str]
_Value = TypeVar("_Value")
# The builder owns a shared Future: even cancellation/termination must release
# its waiters and failed cache slot before the original exception propagates.
_TASK_VIEW_BUILD_FAILURES: tuple[type[BaseException], ...] = (BaseException,)


class _TaskViewCache(Generic[_Value]):
    """Bounded completed values and one in-flight builder per storage/identity key."""

    def __init__(self, ttl: float, capacity: int = 64) -> None:
        self._ttl = ttl
        self._capacity = max(1, capacity)
        self._entries: dict[_TaskCacheKey, tuple[float | None, Future[_Value]]] = {}
        self._lock = threading.Lock()

    def get(self, key: _TaskCacheKey, build: Callable[[], _Value]) -> _Value:
        while True:
            with self._lock:
                now = time.monotonic()
                for expired, (completed, _) in list(self._entries.items()):
                    if completed is not None and now - completed > self._ttl:
                        self._entries.pop(expired)
                cached = self._entries.get(key)
                if cached is not None:
                    future = cached[1]
                    owner = False
                    break
                if len(self._entries) >= self._capacity:
                    completed_key = next(
                        (k for k, (completed, _) in self._entries.items() if completed is not None),
                        None,
                    )
                    if completed_key is not None:
                        self._entries.pop(completed_key)
                if len(self._entries) < self._capacity:
                    future = Future()
                    self._entries[key] = (None, future)
                    owner = True
                    break
                pending = next(iter(self._entries.values()))[1]
            # Pending builders are never evicted: that would permit duplicate work.
            wait((pending,))
        if not owner:
            return future.result()
        try:
            value = build()
        except _TASK_VIEW_BUILD_FAILURES as exc:
            with self._lock:
                self._entries.pop(key)
            future.set_exception(exc)
            raise
        with self._lock:
            if self._ttl:
                self._entries[key] = (time.monotonic(), future)
            else:
                self._entries.pop(key)  # Only overlapping readers share this build.
        future.set_result(value)
        return value


_BACKFILL_DONE = _TaskViewCache[None](_BACKFILL_TTL_SECONDS)
_SNAPSHOTS = _TaskViewCache[str](_SNAPSHOT_TTL_SECONDS)
_COMPACT_READS = _TaskViewCache[bytes](0)


def _task_view_key(repository: AgentRunRepository, principal: AgentPrincipal) -> _TaskCacheKey:
    # A desktop repository can keep its identity while its underlying bind changes.
    return (
        repository,
        repository.storage_identity(),
        json.dumps(asdict(principal), ensure_ascii=False, sort_keys=True),
    )


def _cached_task_snapshot(key: _TaskCacheKey, build: Callable[[], str]) -> str:
    return _SNAPSHOTS.get(key, build)


def _backfill_task_records(repository: AgentRunRepository, principal: AgentPrincipal) -> None:
    def backfill() -> None:
        known = repository.task_keys(user_id=principal.user_id)
        for _run_id, task_id, tenant_id in repository.recent_task_refs(
            user_id=principal.user_id, tenant_id=principal.tenant_id, limit=200
        ):
            if not task_id or tenant_id != principal.tenant_id or (tenant_id, task_id) in known:
                continue
            known.add((tenant_id, task_id))
            # Recency discovers missing tasks; only the complete scoped attempt
            # history can identify their authority. A late older receipt must not
            # become the current task merely because it was updated most recently.
            runs = [
                run
                for run in repository.list_task_runs(user_id=principal.user_id, task_id=task_id)
                if run.user_id == principal.user_id and tenant_id_of_run(run) == tenant_id
            ]
            if not runs:
                continue
            try:
                attempts = [max(1, int(task_context_of(run).get("attempt") or 1)) for run in runs]
            except (TypeError, ValueError):
                continue
            highest = max(attempts)
            latest = [
                run for run, attempt in zip(runs, attempts, strict=True) if attempt == highest
            ]
            # An absent projection cannot settle two conflicting highest attempts.
            # Keep the records for reconciliation rather than guessing a winner.
            if len(latest) == 1:
                repository.save_task(task_from_run(latest[0]))

    try:
        _BACKFILL_DONE.get(_task_view_key(repository, principal), backfill)
    except RECOVERABLE_ERRORS:
        pass


def matches_current_task_run(task: Any, run: Any, viewer: AgentPrincipal | None) -> bool:
    if run is None:
        return False
    context = task_context_of(run)
    try:
        attempt = max(1, int(context.get("attempt") or 1))
    except (TypeError, ValueError):
        return False
    return (
        run.run_id,
        run.user_id,
        tenant_id_of_run(run),
        str(context.get("task_id") or run.run_id),
        attempt,
    ) == (task.active_run_id, task.user_id, task.tenant_id, task.task_id, task.attempt) and (
        viewer is None or run_owned_by(run, viewer)
    )


def project_task_dimensions(
    task: Any, read_run: Callable[[str], Any], viewer: AgentPrincipal | None
) -> Any:
    snapshot = task.metadata.get("state_dimensions")
    complete = isinstance(snapshot, dict) and all(
        isinstance(snapshot.get(key), str) and snapshot[key] for key in STATE_DIMENSION_FIELDS
    )
    if complete and (task.status != "completed" or snapshot["approval_status"] != "pending"):
        return task
    # Old rows remain unchanged in storage. Only their exact current run can
    # supply phase facts; historical attention is never approval evidence.
    run = read_run(task.active_run_id) if task.active_run_id else None
    matched = matches_current_task_run(task, run, viewer)
    if (
        matched
        and run is not None
        and run.status == "completed"
        and run.metadata.get("cross_module_dispatch") == "approved"
    ):
        from app.application.agent_orchestrator.cross_module_execution import settled_import_status

        phase = settled_import_status(run)
        if phase is not None:
            dimensions = {
                **run_state_dimensions(run),
                "execution_status": phase,
                "approval_status": "approved",
            }
            attention = task.attention_state
            if attention == "approval_required":
                attention = "result_unread"
            return replace(
                task,
                attention_state=attention,
                metadata={**task.metadata, "state_dimensions": dimensions},
            )
    if complete:
        return task
    return replace(
        task,
        metadata={
            **task.metadata,
            "state_dimensions": run_state_dimensions(run) if matched else {},
            "input_required": run_requires_input(run) if matched else False,
        },
    )


def _task_timeout_observation(run: Any, execution: Any) -> dict[str, Any] | None:
    """Read existing timeout evidence; never grant replay or settle the task."""
    from app.application.agent_orchestrator.run_diagnostics import diagnose_run

    if execution is not None and execution.state == "timed_out":
        return {"code": "timeout", "confirmed": True, "source": "queue"}
    if run.status == "timed_out":
        return {"code": "timeout", "confirmed": True, "source": "run"}
    finding = diagnose_run(run, execution, now=time.time())
    if finding and finding.get("kind") in {
        "deadline_exceeded",
        "lease_expired",
        "queue_overdue",
        "progress_stalled",
    }:
        return {"code": finding["code"], "confirmed": False, "source": "diagnostic"}
    return None


def _task_envelope(
    orchestrator: AgentOrchestrator,
    task: Any,
    *,
    include_runs: bool = True,
    executions: dict[str, Any] | None = None,
    active_runs: dict[str, Any] | None = None,
    controls: dict[str, Any] | None = None,
    execution_repository: TaskExecutionRepository | None = None,
    viewer: AgentPrincipal | None = None,
    cron_page: list[Any] | None = None,
    snapshot_only: bool = False,
    compact: bool = False,
    lite: bool = False,
) -> dict[str, Any]:
    if include_runs:
        runs = (
            cron_page
            if cron_page is not None
            else [
                run
                for run in orchestrator.list_task_runs(user_id=task.user_id, task_id=task.task_id)
                if tenant_id_of_run(run) == task.tenant_id
            ]
        )
        active = next((run for run in runs if run.run_id == task.active_run_id), None)
        if active is None and task.active_run_id:
            # Older saved task keys may predate the history index. Resolve only
            # the linked ID; the same identity / attempt / viewer guard follows.
            active = orchestrator.get_run(task.active_run_id)
    elif active_runs is not None:
        active = active_runs.get(task.active_run_id)
        runs = []
    else:
        active = orchestrator.get_run(task.active_run_id) if task.active_run_id else None
        runs = []
    if not matches_current_task_run(task, active, viewer):
        active = None
    task = project_task_dimensions(task, lambda _: active, viewer)
    if executions is None:
        run_ids = [run.run_id for run in runs]
        if active is not None and active.run_id not in run_ids:
            run_ids.append(active.run_id)
        executions = (execution_repository or get_task_execution_repository()).list_for_run_ids(
            run_ids
        )
    execution = None
    timeout_observation = None
    if active is not None:
        execution = execution_for_run(active, executions.get(active.run_id))
        timeout_observation = _task_timeout_observation(active, execution)
        progress = task_progress_snapshot(active, viewer=viewer)
        task = replace(
            task,
            metadata={**task.metadata, "progress": progress},
        )
        active = project_execution_failure(active, execution)
    payload = project_execution_failure(task, execution, current_run=active).to_dict()
    if active is not None:
        payload["progress"] = payload.get("progress") or task.metadata.get("progress")
    payload["runs"] = [
        public_run_dict(
            project_execution_failure(run, execution_for_run(run, executions.get(run.run_id))),
            read_run=orchestrator.get_run,
            principal=viewer,
        )
        for run in runs
    ]
    payload["active_run"] = (
        public_run_dict(
            active, read_run=orchestrator.get_run, principal=viewer, compact=compact, lite=lite
        )
        if active is not None
        else None
    )
    if include_runs and active is not None:
        payload["active_run"] = _with_related_artifacts(orchestrator, active, payload["active_run"])
    payload["capabilities"] = task_capabilities(active) if active is not None else {}
    command = None
    if active is not None:
        command = (
            controls.get(active.run_id)
            if controls is not None
            else orchestrator.latest_task_control(active.run_id)
        )
    payload["control_command"] = command.to_dict() if command is not None else None
    payload["timeout_observation"] = timeout_observation
    payload["execution"] = execution.to_dict() if execution is not None else None
    if snapshot_only:
        from app.application.agent_orchestrator.run_diagnostic_evidence import task_history_evidence

        payload["snapshot_only"] = True
        payload["capabilities"] = {}
        payload["history_executions"] = [
            task_history_evidence(task, run, executions.get(run.run_id)) for run in runs
        ]
    return cast("dict[str, Any]", payload)


def _with_related_artifacts(
    orchestrator: AgentOrchestrator, run: Any, payload: dict[str, Any]
) -> dict[str, Any]:
    """Merge parent and authorized child outputs with authoritative producer identity."""
    artifacts: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    def append_from(producer_run_id: str, values: Any) -> None:
        if not isinstance(values, list):
            return
        for raw in values:
            if not isinstance(raw, dict):
                continue
            artifact = dict(raw)
            artifact["run_id"] = producer_run_id
            artifact_id = str(artifact.get("artifact_id") or "")
            uri = str(artifact.get("uri") or "")
            identity = artifact_id or uri
            if not identity:
                continue
            key = (producer_run_id, identity)
            if key in seen:
                continue
            seen.add(key)
            artifacts.append(artifact)

    append_from(str(run.run_id), payload.get("artifacts"))
    calls = (getattr(run, "metadata", {}) or {}).get("xiaox_runtime") or {}
    calls = calls.get("calls") if isinstance(calls, dict) else {}
    if isinstance(calls, dict):
        for call in calls.values():
            child_id = str(call.get("child_run_id") or "") if isinstance(call, dict) else ""
            if not child_id:
                continue
            child = orchestrator.get_run(child_id)
            if (
                child is None
                or child.user_id != run.user_id
                or tenant_id_of_run(child) != tenant_id_of_run(run)
            ):
                continue
            append_from(str(child.run_id), public_run_dict(child).get("artifacts"))
    if artifacts:
        payload["artifacts"] = artifacts
    return payload


def _execution_map(
    tasks: list[Any], *, queue: TaskExecutionRepository | None = None
) -> dict[str, Any]:
    run_ids = [str(task.active_run_id or "") for task in tasks if task.active_run_id]
    return (queue or get_task_execution_repository()).list_for_run_ids(run_ids)


_CRON_TASK = re.compile(r"employee_cron_[0-9a-f]{40}")


def _original_cron_run(run: Any, task_id: str, principal: AgentPrincipal) -> bool:
    from app.application.employee_runtime.scheduler_canonical import cron_task_correlation
    from app.application.workflow.workflow_types import plan_from_dict

    try:
        return bool(
            run is not None
            and run_owned_by(run, principal)
            and run.metadata["task_context"]["task_id"] == task_id
            and cron_task_correlation(
                run, run.metadata["runtime_context"], plan_from_dict(run.metadata["plan"])
            )
        )
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return False


def _read_task_envelope(
    repository: AgentRunRepository,
    task_id: str,
    principal: AgentPrincipal,
    *,
    include_runs: bool = True,
    history_before: str = "",
    snapshot_only: bool = False,
) -> dict[str, Any] | JSONResponse:
    with task_state_snapshot(repository, get_task_execution_repository()) as (runs, queue):
        orchestrator = AgentOrchestrator(repository=runs)
        task = orchestrator.get_task(
            user_id=principal.user_id, task_id=task_id, tenant_id=principal.tenant_id
        )
        page = None
        next_cursor = ""
        cron = include_runs and _CRON_TASK.fullmatch(task_id) is not None
        scopes = (
            orchestrator.list_run_scopes(user_id=principal.user_id, task_ids={task_id})
            if cron and task is not None
            else None
        )
        if task is None or not task_scope_matches(orchestrator, task, principal, scopes):
            return JSONResponse({"success": False, "message": "任务不存在"}, status_code=404)
        if cron:
            from app.application.agent_orchestrator.task_execution_sql_repository import (
                SQLAlchemyTaskExecutionRepository,
            )

            if len(history_before) > 96:
                return JSONResponse({"success": False, "message": "无效的轮次"}, status_code=400)
            if not isinstance(queue, SQLAlchemyTaskExecutionRepository):
                return JSONResponse(
                    {"success": False, "message": "无法核对定时账本"}, status_code=409
                )
            ids, next_cursor = queue.cron_run_ids(
                task_id=task_id,
                user_id=principal.user_id,
                tenant_id=principal.tenant_id,
                before=history_before,
            )
            saved = runs.get_many(list(dict.fromkeys([*ids, task.active_run_id])))
            if not ids or any(
                not _original_cron_run(saved.get(key), task_id, principal)
                or saved[key].run_id != key
                for key in [*ids, task.active_run_id]
            ):
                return JSONResponse(
                    {"success": False, "message": "无法核对原轮次"}, status_code=404
                )
            page = [saved[key] for key in ids]
        data = _task_envelope(
            orchestrator,
            task,
            include_runs=include_runs,
            execution_repository=queue,
            viewer=principal,
            cron_page=page,
            snapshot_only=snapshot_only,
        )
        if page is not None:
            data["history_next"] = next_cursor
            for item, run in zip(data["runs"], page, strict=True):
                item["scheduled_for"] = run.metadata["cron_occurrence"]["scheduled_for"]
        return success(data)


def _task_stream_snapshots(
    tasks: list[Any], runs: AgentRunRepository, queue: TaskExecutionRepository, viewer: AgentPrincipal
) -> list[dict[str, Any]]:
    executions = _execution_map(tasks, queue=queue)
    active_runs = runs.get_many([task.active_run_id for task in tasks if task.active_run_id])
    snapshots = []
    for task in tasks:
        active = active_runs.get(task.active_run_id)
        if not matches_current_task_run(task, active, viewer):
            active = None
        task = project_task_dimensions(task, active_runs.get, viewer)
        execution = execution_for_run(active, executions.get(task.active_run_id))
        if active is not None:
            active = project_execution_failure(active, execution)
        payload = project_execution_failure(task, execution, current_run=active).to_dict()
        payload.update(
            runs=[],
            active_run=None,
            capabilities={},
            control_command=None,
            execution=execution.to_dict() if execution is not None else None,
        )
        # A verified run omitted by this lightweight view is not a rejection.
        # Preserve explicit null only when the current-run guard rejected it.
        if active is not None:
            payload.pop("active_run")
        snapshots.append(payload)
    return snapshots


def _task_progress_overview(
    tasks: list[Any], runs: AgentRunRepository, queue: TaskExecutionRepository, viewer: AgentPrincipal
) -> dict[str, int]:
    executions = _execution_map(tasks, queue=queue)
    # Ordinary task rows already contain the fields used by the aggregate.
    # Only a stopped queue could change its counters; validate that exact run.
    candidates = [
        task.active_run_id
        for task in tasks
        if task.active_run_id and execution_stop_state(task, executions.get(task.active_run_id))
    ]
    stopped = runs.get_many(candidates) if candidates else {}
    snapshots = []
    for task in tasks:
        active = stopped.get(task.active_run_id)
        if active is not None and matches_current_task_run(task, active, viewer):
            execution = execution_for_run(active, executions.get(active.run_id))
            task = project_execution_failure(task, execution)
        snapshots.append(task.to_dict())
    percents: list[int] = []
    for item in snapshots:
        try:
            value = int((item.get("progress") or {}).get("percent") or 0)
        except (TypeError, ValueError):
            value = 0
        percents.append(max(0, min(100, value)))
    return {
        "task_count": len(snapshots),
        "active_count": sum(
            str(item.get("status") or "") in {"queued", "planning", "running", "retrying", "paused"}
            for item in snapshots
        ),
        "attention_count": sum(
            str(item.get("status") or "") in {"waiting_user", "blocked", "failed", "unknown"}
            for item in snapshots
        ),
        "completed_count": sum(str(item.get("status") or "") == "completed" for item in snapshots),
        "overall_percent": round(sum(percents) / len(percents)) if percents else 0,
    }


@router.get("/api/agent/tasks", response_model=None)
def list_agent_tasks(
    limit: int = Query(default=50, ge=1, le=200),
    include_archived: bool = Query(default=False),
    principal: AgentPrincipal = Depends(require_agent_principal),
    compact: bool = False,
) -> dict[str, Any] | Response:
    def read(storage: object | None = None) -> dict[str, Any]:
        _backfill_task_records(repository, principal)
        with task_state_snapshot(
            repository, get_task_execution_repository(), expected_storage=storage
        ) as (runs, queue):
            orchestrator = AgentOrchestrator(repository=runs)
            tasks = scoped_tasks(
                orchestrator,
                principal=principal,
                limit=limit,
                include_archived=include_archived,
            )
            executions = _execution_map(tasks, queue=queue)
            # Fetch the current runs and their latest commands once in the
            # same read snapshot, instead of two round trips per task.
            run_ids = [task.active_run_id for task in tasks if task.active_run_id]
            active_runs = runs.get_many(run_ids)
            controls = runs.latest_task_controls(run_ids)
            rows = [
                _task_envelope(
                    orchestrator,
                    task,
                    include_runs=False,
                    executions=executions,
                    active_runs=active_runs,
                    controls=controls,
                    viewer=principal,
                    compact=compact,
                    lite=compact and index >= 2,
                )
                for index, task in enumerate(tasks)
            ]
        return success(rows, count=len(rows))

    try:
        repository = get_agent_run_repository()
        if not compact:
            return read()
        owner, storage, identity = _task_view_key(repository, principal)
        key = (owner, (storage, limit, include_archived), identity)
        # success() already produced JSON-safe, redacted data. Encode once in the
        # sync worker, never walk a large task history on the ASGI event loop.
        body = _COMPACT_READS.get(key, lambda: bytes(JSONResponse(read(storage)).body))
        return Response(body, media_type="application/json")
    except RECOVERABLE_ERRORS:
        return internal_error_response("list agent tasks")


def _stored_task_replay(run: Any) -> tuple[dict[str, Any], int] | None:
    context = getattr(run, "metadata", {}) or {}
    runtime = context.get("runtime_context") if isinstance(context, dict) else {}
    checkpoint = runtime.get("cross_module_checkpoint") if isinstance(runtime, dict) else {}
    if not isinstance(checkpoint, dict):
        return None
    from app.application.agent_orchestrator.cross_module_chain import (
        load_cross_module_http_result,
    )

    stored = load_cross_module_http_result(
        str(checkpoint.get("tenant_id") or ""),
        str(checkpoint.get("idempotency_key") or ""),
        runtime_context=runtime,
    )
    if stored is None:
        return None
    return dict(stored["body"]), int(stored.get("http_status") or 200)


@router.get("/api/agent/task-runtime", response_model=None)
def get_agent_task_runtime(
    principal: AgentPrincipal = Depends(require_agent_principal),
) -> dict[str, Any] | JSONResponse:
    try:
        snapshot = get_agent_task_dispatcher().snapshot()
        orchestrator = AgentOrchestrator()
        active_count = 0
        for item in cast(list[dict[str, Any]], snapshot["active"]):
            run = orchestrator.get_run(str(item["run_id"]))
            if (
                run is not None
                and run.user_id == principal.user_id
                and tenant_id_of_run(run) == principal.tenant_id
                and mod_id_of_run(run)
                == str((principal.mod_authorization or {}).get("mod_id") or "")
            ):
                active_count += 1
        with task_state_snapshot(get_agent_run_repository(), get_task_execution_repository()) as (
            runs,
            queue,
        ):
            tasks = scoped_tasks(
                AgentOrchestrator(repository=runs),
                principal=principal,
                limit=200,
                include_archived=False,
            )
            progress = _task_progress_overview(tasks, runs, queue, principal)
        executor = {}
        if principal.is_admin:
            import socket

            from app.infrastructure.workspace import workspace_root

            executor = {
                "executor": {
                    "host": socket.gethostname(),
                    "workspace_root": str(workspace_root()),
                    "engine": "langgraph",
                }
            }
        return success(
            {
                "running": bool(snapshot["running"]),
                "max_workers": int(cast(Any, snapshot["max_workers"])),
                "active_count": active_count,
                "progress": progress,
                **executor,
            }
        )
    except RECOVERABLE_ERRORS:
        return internal_error_response("get agent task runtime")


def _management_task_response(
    params: dict, context: dict, principal: AgentPrincipal, task_id: str
) -> JSONResponse | None:
    from app.application.admin_control.duty_dispatch import (
        dispatch_management_employee,
        management_dispatch_target,
    )
    from app.application.employee_runtime.loader import candidate_pack_ids
    from app.mod_sdk.duty_roster import is_retired_duty_employee_id

    raw_id = next(
        (params[k] for k in ("employee_id", "pack_id", "tool_name", "id") if params.get(k)), ""
    )
    ids = candidate_pack_ids(str(raw_id))
    if any(is_retired_duty_employee_id(item) for item in ids):
        return JSONResponse({"success": False, "error_code": "employee_retired"}, status_code=410)
    target = next((item for item in ids if management_dispatch_target(item)), None)
    if target is None or (
        target == "user-customer-service-officer"
        and context.get("source") != "admin_employee_workspace"
        and (principal.tenant_id or not principal.is_admin or principal.mod_authorization)
    ):
        return None
    service = AgentOrchestrator()
    previous = service.get_task(
        user_id=principal.user_id, tenant_id=principal.tenant_id, task_id=task_id
    )
    if previous is not None:
        original = service.get_run(previous.root_run_id or previous.active_run_id)
        if original is None:
            raise UnifiedTaskConflictError("原任务回执无法核实")
        if not original.metadata.get("management_dispatch_sha256"):
            # Re-open pre-migration tasks through their original scoped fingerprint.
            return None
    if target != params.get("employee_id"):
        raise UnifiedTaskError("管理端派工须使用正式员工 employee_id")
    receipt = dispatch_management_employee(params, {**context, "turn_id": task_id}, task_id=task_id)
    run_id = str(receipt.get("run_id") or "")
    if receipt.get("error_code") or not run_id:
        return JSONResponse(
            {
                "success": False,
                "error_code": receipt.get("error_code"),
                "message": receipt.get("error") or receipt.get("message") or "小X未受理派工",
            },
            status_code=403 if receipt.get("execution_state") == "blocked" else 409,
        )
    run = service.get_run(run_id)
    if run is None or not run_owned_by(run, principal):
        raise UnifiedTaskConflictError("缺少原派工回执")
    response = run_response(run, principal=principal)
    response["deduplicated"] = receipt.get("deduplicated") is True
    return JSONResponse(response, status_code=202 if run.status == "queued" else 200)


@router.post("/api/agent/tasks", response_model=None)
def create_agent_task(
    body: dict[str, Any] = Depends(admitted_task_body),
    principal: AgentPrincipal = Depends(require_agent_principal),
) -> dict[str, Any] | JSONResponse:
    from app.application.admin_control.cron_authority import occurrence_scope

    with occurrence_scope(body):
        return _create_admitted_task(body, principal)


def _create_admitted_task(body: dict[str, Any], principal: AgentPrincipal) -> JSONResponse:
    data = body or {}
    params = data.get("params") or {}
    runtime_context_raw = data.get("runtime_context") or {}
    if not isinstance(params, dict) or not isinstance(runtime_context_raw, dict):
        return JSONResponse(
            {"success": False, "message": "params 与 runtime_context 必须是对象"},
            status_code=400,
        )
    runtime_context = authenticated_runtime_context(runtime_context_raw, principal)
    try:
        if (
            runtime_context.get("source") == "admin_employee_workspace"
            and data.get("tool_id") == "employee"
        ):
            from app.application.employee_runtime.loader import candidate_pack_ids
            from app.application.employee_runtime.tool_scope import host_employee_denial

            employee_input = params.get("input")
            denial = host_employee_denial(
                candidate_pack_ids(str(params.get("employee_id") or params.get("pack_id") or "")),
                employee_input if isinstance(employee_input, dict) else {},
                runtime_context,
            )
            if denial:
                return JSONResponse(
                    {
                        "success": False,
                        "message": denial["error"],
                        "error_code": denial["error_code"],
                    },
                    status_code=403,
                )
        task_id = str(data.get("task_id") or "").strip()
        if not task_id or len(task_id) > 160 or "/" in task_id:
            return JSONResponse(
                {
                    "success": False,
                    "message": "task_id 不能为空、不能含 /，且长度不能超过 160",
                },
                status_code=400,
            )
        message = str(data.get("message") or data.get("title") or "")
        with run_operation_lock(f"task:{principal.user_id}:{task_id}"):
            if (data.get("tool_id"), data.get("action")) == ("employee", "execute"):
                managed = _management_task_response(params, runtime_context, principal, task_id)
                if managed is not None:
                    return managed
            result = create_unified_task(
                orchestrator=AgentOrchestrator(),
                user_id=principal.user_id,
                task_id=task_id,
                title=str(data.get("title") or ""),
                message=message,
                tool_id=str(data.get("tool_id") or ""),
                action=str(data.get("action") or ""),
                params=params,
                runtime_context=runtime_context,
            )
            projected = project_rejected_approval(result.run)
            replay = _stored_task_replay(projected)
            if result.deduplicated and replay is not None:
                body, status_code = replay
                body["deduplicated"] = True
                body["idempotent_replay"] = True
                return JSONResponse(body, status_code=status_code)
            if (
                result.deduplicated
                and projected.status == "queued"
                and get_task_execution_repository().get(projected.run_id) is None
            ):
                return JSONResponse(
                    {
                        "success": False,
                        "error_code": "task_execution_receipt_missing",
                        "message": "原任务缺少执行队列回执，请核对原任务",
                        "run_id": projected.run_id,
                        "task_id": task_id,
                        "deduplicated": True,
                        "reconciliation_required": True,
                    },
                    status_code=409,
                )
            result = type(result)(run=projected, deduplicated=result.deduplicated)
        response = run_response(result.run, principal=principal)
        response["deduplicated"] = result.deduplicated
        accepted = {"queued", "waiting_user", "waiting_approval"}
        return JSONResponse(response, status_code=202 if result.run.status in accepted else 200)
    except UnifiedTaskConflictError:
        return JSONResponse({"success": False, "message": "任务状态冲突"}, status_code=409)
    except UnifiedTaskError as exc:
        return JSONResponse(
            {"success": False, "message": str(exc) or "任务参数无效"}, status_code=400
        )
    except RuntimeError:
        error_response = internal_error_response("create agent task")
        error_response.status_code = 503
        return error_response
    except RECOVERABLE_ERRORS:
        return internal_error_response("create agent task")


@router.get("/api/agent/tasks/events/stream", response_model=None)
async def stream_agent_tasks(
    once: bool = Query(default=False),
    principal: AgentPrincipal = Depends(require_agent_principal),
    authorize: StreamAuthorizer = Depends(require_stream_authorizer),
) -> StreamingResponse:
    repository = get_agent_run_repository()

    def encode_snapshot(storage: object) -> str:
        with task_state_snapshot(
            repository, get_task_execution_repository(), expected_storage=storage
        ) as (runs, queue):
            orchestrator = AgentOrchestrator(repository=runs)
            tasks = scoped_tasks(
                orchestrator,
                principal=principal,
                limit=200,
                include_archived=False,
            )
            snapshot = _task_stream_snapshots(tasks, runs, queue, principal)
            return json.dumps(json_safe(snapshot), ensure_ascii=False, sort_keys=True)

    def cached_snapshot() -> str:
        key = _task_view_key(repository, principal)
        return _cached_task_snapshot(key, lambda: encode_snapshot(key[1]))

    shutdown = Event()

    async def event_stream():
        previous = ""
        deadline = time.monotonic() + 60.0
        last_write = time.monotonic()
        while not shutdown.is_set() and time.monotonic() < deadline:
            if not await authorize():
                break
            # Blocking store reads must stay off the event loop that serves every other request.
            # 多个任务中心连接（重连、多个页面）共享同一份快照，避免每个连接
            # 每 250 毫秒各自重建一次完整任务列表。
            encoded = await asyncio.to_thread(cached_snapshot)
            if encoded != previous:
                if not await authorize():
                    break
                previous = encoded
                last_write = time.monotonic()
                yield f"event: task.snapshot\ndata: {encoded}\n\n"
            elif time.monotonic() - last_write >= _STREAM_HEARTBEAT_SECONDS:
                # Keep an idle SSE connection open without inventing a task update.
                last_write = time.monotonic()
                yield ": keep-alive\n\n"
            if once:
                break
            await asyncio.sleep(_STREAM_INTERVAL_SECONDS)
        yield "event: stream.closed\ndata: {}\n\n"

    return ResumableEventStream(event_stream(), shutdown)


@router.get("/api/agent/tasks/{task_id}/snapshot", response_model=None)
def get_agent_task_snapshot(
    task_id: str,
    response: Response,
    principal: AgentPrincipal = Depends(require_agent_principal),
    history_before: str = "",
) -> dict[str, Any] | JSONResponse:
    """Read the committed task and queue without repairing approval receipts."""
    try:
        result = _read_task_envelope(
            get_agent_run_repository(),
            task_id,
            principal,
            history_before=history_before,
            snapshot_only=True,
        )
    except RECOVERABLE_ERRORS:
        result = internal_error_response("get agent task snapshot")
    target = result if isinstance(result, JSONResponse) else response
    target.headers["Cache-Control"] = "private, no-store"
    return result


@router.get("/api/agent/tasks/{task_id}", response_model=None)
def get_agent_task(
    task_id: str,
    principal: AgentPrincipal = Depends(require_agent_principal),
    history_before: str = "",
) -> dict[str, Any] | JSONResponse:
    try:
        if _CRON_TASK.fullmatch(task_id) is not None:
            return _read_task_envelope(
                get_agent_run_repository(), task_id, principal, history_before=history_before
            )
        orchestrator = AgentOrchestrator()
        task = orchestrator.get_task(
            user_id=principal.user_id,
            task_id=task_id,
            tenant_id=principal.tenant_id,
        )
        if task is None or not task_scope_matches(orchestrator, task, principal):
            return JSONResponse({"success": False, "message": "任务不存在"}, status_code=404)
        active = orchestrator.get_run(str(task.active_run_id or ""))
        if active is not None and matches_current_task_run(task, active, principal):
            from app.application.agent_orchestrator.cross_module_chain import (
                project_rejected_approval,
            )

            project_rejected_approval(active)
        return _read_task_envelope(get_agent_run_repository(), task_id, principal)
    except RECOVERABLE_ERRORS:
        return internal_error_response("get agent task")


class TaskReadBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    observed_version: str = Field(default="", max_length=64)


@router.post("/api/agent/tasks/{task_id}/read", response_model=None)
def mark_agent_task_read(
    task_id: str,
    body: TaskReadBody | None = None,
    principal: AgentPrincipal = Depends(require_agent_principal),
) -> dict[str, Any] | JSONResponse:
    """Acknowledge a completed workspace result without clearing approval attention."""
    try:
        orchestrator = AgentOrchestrator()
        task = orchestrator.get_task(
            user_id=principal.user_id,
            task_id=task_id,
            tenant_id=principal.tenant_id,
        )
        if task is None or not task_scope_matches(orchestrator, task, principal):
            return JSONResponse({"success": False, "message": "工作区不存在"}, status_code=404)
        task = project_task_dimensions(task, orchestrator.get_run, principal)
        observed = body.observed_version if body else ""
        current = task.result_read_version()
        if observed and current == observed and task.attention_state == "result_unread":
            task.attention_state = ""
            task.metadata = {**dict(task.metadata or {}), "read_at": utc_now_iso(),
                             "observed_read_version": observed}
            orchestrator.save_task(task)
        receipt = _read_task_envelope(
            get_agent_run_repository(), task_id, principal, include_runs=False
        )
        if isinstance(receipt, JSONResponse):
            return receipt
        latest = receipt["data"]
        if (not observed or latest["result_read_version"] != observed or
                latest["attention_state"] == "result_unread"):
            return JSONResponse(
                {**receipt, "success": False, "code": "task_result_changed",
                 "message": "请重新查看当前版本的任务成果后确认已读。"}, status_code=409
            )
        return receipt
    except RECOVERABLE_ERRORS:
        return internal_error_response("mark agent task read")


class DeliveryDecisionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: Literal["accept", "reject"]
    request_id: str = Field(min_length=1, max_length=160)
    manifest_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    notes: str = Field(default="", max_length=4000)


def _task_delivery(
    task_id: str, principal: AgentPrincipal, body: DeliveryDecisionBody | None = None
):
    from app.application.ai_chat.queued_chat_delivery import decide_delivery, delivery_acceptance
    from app.infrastructure.xiaox.binding import XiaoxBindingError

    try:
        orchestrator = AgentOrchestrator()
        task = orchestrator.get_task(
            user_id=principal.user_id, task_id=task_id, tenant_id=principal.tenant_id
        )
        if task is None or not task_scope_matches(orchestrator, task, principal):
            return JSONResponse({"success": False, "message": "任务不存在"}, status_code=404)
        run = orchestrator.get_run(str(task.active_run_id or ""))
        if run is None or not matches_current_task_run(task, run, principal):
            return JSONResponse(
                {"success": False, "code": "delivery_changed", "message": "任务成果版本已变化"},
                status_code=409,
            )
        repository = get_agent_run_repository()
        data = (
            delivery_acceptance(repository, run)
            if body is None
            else decide_delivery(
                repository,
                run,
                context=authenticated_runtime_context({}, principal),
                **body.model_dump(),
            )
        )
        return success(data)
    except XiaoxBindingError as exc:
        message = {
            "owner_changed": "原任务权限已失效",
            "delivery_changed": "任务成果版本已变化，请重新核对",
            "delivery_not_ready": "原任务尚未完成独立验收",
            "delivery_decision_invalid": "签收参数无效；拒收须填写具体问题",
            "delivery_decided": "此交付版本已有签收决定",
            "request_conflict": "同一签收请求已绑定不同内容",
        }.get(exc.code, "原任务交付状态需要重新核对")
        return JSONResponse(
            {"success": False, "code": exc.code, "message": message},
            status_code=403 if exc.code == "owner_changed" else 409,
        )
    except AgentModAuthorizationError:
        return JSONResponse(
            {"success": False, "code": "owner_changed", "message": "原任务权限已失效"},
            status_code=403,
        )
    except RECOVERABLE_ERRORS:
        return internal_error_response("agent task delivery")


@router.get("/api/agent/tasks/{task_id}/delivery", response_model=None)
def get_agent_task_delivery(
    task_id: str, principal: AgentPrincipal = Depends(require_agent_principal)
):
    return _task_delivery(task_id, principal)


@router.post("/api/agent/tasks/{task_id}/delivery", response_model=None)
def decide_agent_task_delivery(
    task_id: str,
    body: DeliveryDecisionBody,
    principal: AgentPrincipal = Depends(require_agent_principal),
):
    return _task_delivery(task_id, principal, body)


@router.post("/api/agent/tasks/{task_id}/archive", response_model=None)
def archive_agent_task(
    task_id: str,
    principal: AgentPrincipal = Depends(require_agent_principal),
) -> dict[str, Any] | JSONResponse:
    try:
        orchestrator = AgentOrchestrator()
        owned = orchestrator.get_task(
            user_id=principal.user_id,
            task_id=task_id,
            tenant_id=principal.tenant_id,
        )
        if owned is None or not task_scope_matches(orchestrator, owned, principal):
            return JSONResponse({"success": False, "message": "任务不存在"}, status_code=404)
        if owned.status not in AGENT_TERMINAL_STATES:
            return JSONResponse(
                {"success": False, "message": "只有终态任务可以归档"},
                status_code=409,
            )
        archived = orchestrator.archive_task(
            user_id=principal.user_id,
            task_id=task_id,
            tenant_id=principal.tenant_id,
            expected_task=owned,
        )
        if archived is None:
            return JSONResponse(
                {"success": False, "message": "任务状态已变化，请重新核对后归档"}, status_code=409
            )
        task = project_task_dimensions(archived, orchestrator.get_run, principal)
        return success(task.to_dict())
    except RECOVERABLE_ERRORS:
        return internal_error_response("archive agent task")


__all__ = ["router"]


@router.post("/api/enterprise/cognition", tags=["enterprise-cognition"])
def cognition(
    body: CognitionRequest,
    principal: AgentPrincipal = Depends(require_agent_principal),
) -> dict[str, Any]:
    context = authenticated_runtime_context({"source": "enterprise_cognition_api"}, principal)
    try:
        result = get_cognition_service().invoke(body.action, body.params, context=context)
        if body.action == "plan":
            return run_response(result, principal=principal)
        verified = cognition_result_verified(body.action, body.params, result)
        return {"success": verified, "data": result}
    except (AgentModAuthorizationError, PermissionError) as exc:
        raise HTTPException(403, "当前账号无权访问该企业状态或任务") from exc
    except ValidationError as exc:
        raise HTTPException(422, "企业认知请求参数无效") from exc
    except ValueError as exc:
        raise HTTPException(409, "实体、目标、指标或原任务请求不一致") from exc
    except _COGNITION_ERRORS as exc:
        logger.exception("enterprise cognition request unavailable")
        raise HTTPException(503, "企业状态或原任务回执暂不可用，请保留原请求编号核对") from exc
