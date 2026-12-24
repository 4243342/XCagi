"""Execution and outcome handling for employee scheduler jobs."""

from __future__ import annotations

import logging
import threading
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.domain.task_lifecycle.results import (
    execution_result_envelopes,
    execution_result_pending_state,
)
from app.utils.operational_errors import BOUNDARY_ERRORS, RECOVERABLE_ERRORS

if TYPE_CHECKING:
    from app.application.employee_runtime.scheduler import EmployeeCronJob
logger = logging.getLogger(__name__)


def _facade() -> Any:
    from app.application.employee_runtime import scheduler

    return scheduler


def _admission_refusal(error: str, **fields: Any) -> tuple[bool, dict[str, Any], str]:
    payload = {"success": False, "error": error, "retryable": False}
    payload.update(fields)
    return False, payload, error


def _manual_session_context(
    session_id: str | None, user_id: int, context: dict[str, Any]
) -> dict[str, Any]:
    """Bind only the official live session; never take identity from input_data."""
    from app.application.facades.session_facade import get_session_service

    identifier = str(session_id or "").strip()
    user = (
        get_session_service().validate_session(identifier)
        if identifier and int(user_id or 0) > 0
        else None
    )
    tenant = getattr(user, "tenant_id", None) if user is not None else None
    if user is None or int(user.id) != int(user_id) or tenant is None:
        return context
    if context.get("tenant_id") is not None and str(context["tenant_id"]) != str(tenant):
        return context
    from app.infrastructure.auth.agent_mod_scope import (
        AgentModAuthorizationError,
        bind_agent_actor_scope,
        bind_agent_mod_scope,
    )

    mod_id = str(context.get("mod_id") or context.get("active_mod_id") or "")
    try:
        binding = bind_agent_actor_scope(
            session_id=identifier, user_id=str(user.id),
            execution_tenant_id=str(tenant), mod_id=mod_id,
        )
        bound = {**context, "user_id": int(user.id), "tenant_id": int(tenant),
                 "session_id": identifier, "_actor_authorization": binding}
        if mod_id:
            bound["_mod_authorization"] = bind_agent_mod_scope(
                session_id=identifier, user_id=str(user.id), mod_id=mod_id,
            )
        return bound
    except (AgentModAuthorizationError, *RECOVERABLE_ERRORS):
        return context


def _execute_job_task(
    job: EmployeeCronJob,
    *,
    task: str | None,
    input_data: dict[str, Any] | None,
    user_id: int,
    workspace_root: str | None,
    session_id: str | None,
    source: str,
    runtime_context: dict[str, Any] | None = None,
) -> tuple[bool, dict[str, Any], str]:
    """Admit the frozen occurrence; only the shared dispatcher executes tools."""
    from app.application.agent_orchestrator.run_repository import get_agent_run_repository
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_orchestrator.task_execution_repository import (
        get_task_execution_repository,
    )
    from app.application.agent_orchestrator.task_execution_sql_repository import (
        SQLAlchemyTaskExecutionRepository,
    )
    from app.application.agent_orchestrator.unified_task import UnifiedTaskConflictError
    from app.application.employee_runtime.scheduler_canonical import (
        read_occurrence,
        submit_occurrence,
    )

    context = dict(runtime_context or {})
    registration_generation = str(context.pop("_cron_registration_generation", "") or "")
    if source == "manual" and (
        str(context.get("user_id") or "") != str(user_id)
        or not isinstance(context.get("_actor_authorization"), dict)
    ):
        context = _manual_session_context(session_id, user_id, context)
    if source != "manual":
        from app.application.tenant_workspace_prefs import workspace_life_identity
        from app.infrastructure.auth.agent_mod_scope import _bound_actor, validate_actor_context
        from app.mod_sdk.product_plane import automatic_employee_runtime_enabled

        reason = "life_actor_unavailable"
        try:
            from app.application.employee_runtime.scheduler_canonical import (
                renew_registered_context,
            )

            if not user_id:
                raise ValueError(reason)
            reason = "scheduled_actor_reauthorization_required"

            context = renew_registered_context(context)
            if validate_actor_context(context) is not None:
                raise ValueError("scheduled_actor_reauthorization_required")
            # Management employees use their original actor scope, not enterprise Life identity.
            management = automatic_employee_runtime_enabled() and getattr(
                _bound_actor(context), "role", None
            ) in {"admin", "superadmin"}
            if not management:
                reason = "life_actor_unavailable"
                identity = workspace_life_identity(user_id)
                if identity is None or str(identity["tenant_id"]) != str(context.get("tenant_id")):
                    raise ValueError("scheduled_enterprise_actor_missing")
        except RECOVERABLE_ERRORS:
            logger.warning("employee cron actor unavailable job_id=%s", job.job_id, exc_info=True)
            error = f"定时任务的原账号无法核验，任务尚未开始：{reason}"
            return _admission_refusal(
                error,
                error_code="scheduled_actor_unavailable",
                execution={"outcome": "not_executed", "committed": False},
            )
    from app.application.admin_control.duty_dispatch import (
        management_dispatch_target,
        platform_employee_actor,
    )

    platform_job = management_dispatch_target(job.employee_id) and platform_employee_actor(context)
    if str(context.get("user_id") or "") != str(user_id) or (
        not context.get("tenant_id") and not platform_job
    ):
        error = "定时任务缺少可信账号与租户绑定，任务尚未执行"
        return _admission_refusal(
            error,
            error_code="employee_cron_identity_required",
            execution_state="blocked",
            execution={"outcome": "not_executed", "committed": False},
        )
    try:
        if workspace_root:
            if context.get("workspace_root") not in {None, "", workspace_root}:
                raise UnifiedTaskConflictError("定时任务的工作区与可信绑定不一致")
            context["workspace_root"] = workspace_root
        repository, queue = get_agent_run_repository(), get_task_execution_repository()
        if not isinstance(repository, SQLAlchemyAgentRunRepository) or not isinstance(
            queue, SQLAlchemyTaskExecutionRepository
        ):
            raise UnifiedTaskConflictError("定时任务需要统一的 SQL 任务与执行队列")
        if (scheduled_for := job.next_run_at) is None:
            raise UnifiedTaskConflictError("定时任务缺少冻结的计划时间")
        # A prior manual admission or a peer scheduler may already have created
        # this slot with different input. Automatic reconciliation reads it, not
        # a new request with changed parameters.
        if source == "cron":
            original = read_occurrence(job, context, repository)
            if original and _slot_admitted({"result": original}, scheduled_for):
                return (
                    bool(original["success"]),
                    original,
                    "" if original["success"] else "请读取或处理原定时任务",
                )
            if getattr(job, "schedule_depends_on", ()) and not _dependencies_ready(
                _scheduled_dependencies(job), context, repository, scheduled_for
            ):
                return _admission_refusal(
                    "定时前置任务未完成，等待同账号的权威回执",
                    error_code="employee_cron_dependency_pending",
                    execution={"outcome": "not_executed", "committed": False},
                )
        result = submit_occurrence(
            job,
            task=task or job.task,
            payload=dict(input_data or {}),
            context=context,
            scheduled_for=scheduled_for,
            repository=repository,
            queue=queue,
            automatic=source == "cron",
            registration_generation=registration_generation,
        )
        return (
            bool(result["success"]),
            result,
            "" if result["success"] else "请读取或处理原定时任务",
        )
    except UnifiedTaskConflictError as exc:
        return _admission_refusal(
            str(exc),
            error_code="employee_cron_scope_conflict",
            execution_state="blocked",
            execution={"outcome": "not_executed", "committed": False},
        )
    except RECOVERABLE_ERRORS:
        logger.exception("employee cron admission unavailable")
        error = "定时任务状态暂不可核对，请读取原任务，勿重新派发"
        return _admission_refusal(error, execution_state="unknown", reconciliation_required=True)


def _apply_job_outcome(
    job: EmployeeCronJob,
    *,
    ok: bool,
    error: str,
    duration_ms: float,
    finished: datetime,
    result: dict[str, Any] | None = None,
) -> None:
    """Project one scoped receipt onto a response copy; never schedule retries."""
    job.running = False
    job.runs_total += 1
    job.last_run_at = finished
    job.last_duration_ms = duration_ms
    pending = execution_result_pending_state(result or {})
    job.pending_execution = {}
    if pending:
        job.last_status = pending
        job.last_error = "原任务尚未完成或结果待核对，请处理原任务，不可重新派发。"
        job.retry_count = 0
        job.next_retry_at = job.next_run_at = None
        job.pending_execution = {"execution_state": pending}
        for envelope in execution_result_envelopes(result or {}):
            for key in ("run_id", "agent_run_id", "task_id", "execution_id"):
                value = envelope.get(key)
                if isinstance(value, (str, int)) and not isinstance(value, bool) and value:
                    job.pending_execution.setdefault(key, str(value))
    elif ok:
        job.success_count += 1
        job.last_status = "success"
        job.last_error = ""
        job.retry_count = 0
        job.next_retry_at = None
        _facade()._last_error = ""
    else:
        job.failure_count += 1
        job.last_error = error or "employee task failed"
        _facade()._last_error = job.last_error
        if (result or {}).get("error_code") == "scheduled_actor_unavailable" or (
            _facade()._is_non_retryable_configuration_error(job.last_error)
        ):
            job.last_status = "blocked_config"
            job.retry_count = 0
            job.next_retry_at = None
            logger.warning("employee cron job blocked by configuration job_id=%s", job.job_id)
        else:
            job.last_status = "failed"
            job.retry_count = 0
            job.next_retry_at = None
    if not pending and job.enabled:
        try:
            tz = ZoneInfo(job.timezone or "UTC")
        except ZoneInfoNotFoundError:
            tz = ZoneInfo("UTC")
        job.next_run_at = _facade()._next_daily_run(datetime.now(tz), job.hour, job.minute, job.weekdays, job.monthdays)
    if pending or job.last_status in {"blocked_config", "failed"}:
        _facade()._invoke_alert_hook(job.job_id, job.last_error, job.to_dict())


def _slot_admitted(row: dict[str, Any], scheduled_for: datetime | None) -> bool:
    result = row.get("result") or {}
    if not result.get("run_id") or scheduled_for is None:
        return False
    try:
        saved = datetime.fromisoformat(result["scheduled_for"])
        return saved.tzinfo is not None and saved >= scheduled_for
    except (KeyError, TypeError, ValueError):
        return False


def _latest_due_slot(job: EmployeeCronJob, now: datetime) -> datetime:
    """Coalesce downtime to the latest elapsed daily slot, not tomorrow's slot."""
    local = now.astimezone(ZoneInfo(job.timezone or "UTC"))
    return _facade()._latest_daily_run(local, job.hour, job.minute, job.weekdays, job.monthdays)


def _covers_slot(receipt: dict[str, Any] | None, slot: datetime) -> bool:
    return bool(
        receipt and receipt.get("task_id") and _slot_admitted({"result": receipt}, slot)
    )


def _scheduled_dependencies(job: EmployeeCronJob) -> list[EmployeeCronJob | None]:
    from copy import deepcopy

    with _facade()._lock:
        return [
            deepcopy(_facade()._jobs.get(key)) if key != job.job_id else None
            for key in getattr(job, "schedule_depends_on", ())
        ]


def _dependencies_ready(dependencies, context, repository, slot) -> bool:
    from app.application.employee_runtime.scheduler_canonical import dependency_succeeded

    for dependency in dependencies:
        if dependency is None or not dependency.enabled:
            return False
        required = _latest_due_slot(dependency, slot)
        if required > min(slot, datetime.now(UTC)) or not dependency_succeeded(
            dependency, context, repository, required
        ):
            return False
    return True


def _tick_still_active(configured, original_due):
    scheduler = _facade()
    current = scheduler._jobs.get(configured.job_id)
    return (
        current is configured
        and current.enabled
        and current.next_run_at == original_due
        and scheduler._auto_cron_enabled()
        and not (threading.current_thread() is scheduler._thread and scheduler._stop_event.is_set())
    )


def _automatic_tick(job, configured, original_due, repository, dependencies, candidates=None):
    from copy import copy

    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_orchestrator.unified_task import UnifiedTaskConflictError
    from app.application.employee_runtime.scheduler_admission import observe_discovery
    from app.application.employee_runtime.scheduler_canonical import (
        read_occurrence,
        registered_contexts,
        renew_registered_context,
    )
    from app.application.employee_runtime.scheduler_scoped_admission import (
        observe_scoped,
        scoped_status,
    )

    # Once SQL admission has been deferred, keep its identity across daily boundaries.
    now = datetime.now(UTC)
    if (
        (job.monthdays or job.weekdays != _facade().DAILY_WEEKDAYS)
        and original_due is not None and original_due > now
    ):
        # A restricted plan must not admit a past slot on an early cron tick.
        return {"success": False, "admitted": False, "admission_complete": False,
                "error_code": "employee_cron_not_due", "job": configured.to_dict()}
    if job.next_retry_at is not None and original_due is not None and original_due <= now:
        slot = original_due
    else:
        slot = _latest_due_slot(job, now)
    job.next_run_at = slot
    receipts = []
    unaccounted = 0
    dependency_pending = False
    discovery_failed = False
    try:
        if not isinstance(repository, SQLAlchemyAgentRunRepository):
            raise UnifiedTaskConflictError("定时任务需要统一 SQL 事实源")
        contexts = (registered_contexts(job, repository) if candidates is None
                    else registered_contexts(job, repository, candidates))
    except (UnifiedTaskConflictError, *RECOVERABLE_ERRORS):
        contexts = []
        discovery_failed = True
    with _facade()._lock:
        discovery_is_current = _tick_still_active(configured, original_due)
    discovery_audit = (observe_discovery(job, slot, failed=discovery_failed)
                       if discovery_is_current else {"audit_status": "cancelled"})
    audit_unavailable = False
    routing_unavailable = False
    for index, context in enumerate(contexts):
        with _facade()._lock:
            if not _tick_still_active(configured, original_due):
                unaccounted += len(contexts) - index
                break
        reason = None
        generation = ""
        account_slot = slot
        try:
            generation = context.pop("_cron_registration_generation", "")
            context = renew_registered_context(context)
            if generation:
                prior = scoped_status(job, context, repository)
                if prior and prior["status"] == "pending":
                    account_slot = min(slot, datetime.fromisoformat(prior["scheduled_for"]))
            account_job = copy(job)
            account_job.next_run_at = account_slot
            original = read_occurrence(job, context, repository)
            if _covers_slot(original, account_slot):
                receipt = original
            elif not _dependencies_ready(dependencies, context, repository, account_slot):
                dependency_pending = True
                unaccounted += 1
                continue
            else:
                _, receipt, _ = _facade()._execute_job_task(
                    account_job,
                    task=None,
                    input_data=None,
                    user_id=int(context["user_id"]),
                    workspace_root=context.get("workspace_root"),
                    session_id=None,
                    source="cron",
                    runtime_context={**context, "_cron_registration_generation": generation},
                )
            receipts.append(receipt)
            if not _covers_slot(receipt, account_slot):
                unaccounted += 1
                if receipt.get("error_code") == "employee_cron_dependency_pending":
                    dependency_pending = True
                    continue
                reason = "admission_unconfirmed"
            elif account_slot < slot:
                # The restored occurrence has priority; keep the current slot due.
                unaccounted += 1
        except BOUNDARY_ERRORS:
            unaccounted += 1
            reason = "scope_or_readback_unavailable"
            logger.warning("employee cron scope or occurrence unavailable job_id=%s", job.job_id)
        if generation:
            with _facade()._lock:
                still_active = _tick_still_active(configured, original_due)
            if still_active:
                observation = observe_scoped(job, context, generation, repository, account_slot, failure=reason)
                audit_unavailable |= observation == "unknown"
                routing_unavailable |= observation in {"unknown", "scope_unavailable", "no_registration"}
        elif reason:
            # A legacy task is dispatchable but supplies no explicit notice recipient.
            routing_unavailable = True
    with _facade()._lock:
        current_tick = _tick_still_active(configured, original_due)
    routing_audit = (observe_discovery(job, slot, failed=routing_unavailable, scope_routing=True)
                     if current_tick and not discovery_failed else {"audit_status": "not_evaluated"})

    # A durable run for the requested slot, not business success, accounts for
    # admission. Failed discovery, blocked prior runs and dependency waits retain
    # a bounded read/admission recheck; never replay an existing business effect.
    now = datetime.now(ZoneInfo(job.timezone or "UTC"))
    with _facade()._lock:
        current = _facade()._jobs.get(job.job_id)
        active = _tick_still_active(configured, original_due)
        if active:
            if discovery_failed or unaccounted:
                current.next_run_at = slot
                current.retry_count = min(current.retry_count + 1, 6)
                current.next_retry_at = now.astimezone(UTC) + timedelta(
                    seconds=min(300, 15 * 2 ** (current.retry_count - 1))
                )
                current.last_error = (
                    "正在等待前置任务的原轮次回执。若前置任务已完成，请用原账号核对该次执行。"
                    if dependency_pending
                    else "定时轮次尚未全部入账；将重新核对原任务"
                )
            else:
                elapsed = _latest_due_slot(job, now)
                current.next_run_at = elapsed if elapsed > slot else _facade()._next_daily_run(
                    now, job.hour, job.minute, job.weekdays, job.monthdays
                )
                current.retry_count = 0
                current.next_retry_at = None
                current.last_error = ""
        snapshot = (current or configured).to_dict()
    return {
        "success": (
            active
            and bool(receipts)
            and not discovery_failed
            and not unaccounted
            and all(row.get("success") is True for row in receipts)
        ),
        "scheduled_for": slot.astimezone(UTC).isoformat(),
        "discovery_audit": discovery_audit,
        "scoped_audit_unavailable": audit_unavailable,
        "routing_audit": routing_audit,
        "admission_complete": active and not discovery_failed and not unaccounted,
        "admitted": active and bool(receipts) and not discovery_failed and not unaccounted,
        **({"error_code": "employee_cron_registration_required"}
           if not contexts and not discovery_failed else {}),
        "job": snapshot,
        "registered_scopes": len(contexts),
        "unaccounted_scopes": unaccounted,
    }


def run_employee_cron_job(
    job_id: str,
    *,
    task: str | None = None,
    input_data: dict[str, Any] | None = None,
    user_id: int = 0,
    workspace_root: str | None = None,
    session_id: str | None = None,
    source: str = "manual",
    runtime_context: dict[str, Any] | None = None,
    _discovery_candidates=None,
) -> dict[str, Any]:
    """Submit one configured occurrence under the original SQL task identity.

    In-memory jobs contain schedule configuration only. Restart, parallel callers
    and a different tenant must all consult their own canonical task/run.
    """
    import copy

    from app.application.agent_orchestrator.run_repository import get_agent_run_repository

    jid = str(job_id or "").strip()
    with _facade()._lock:
        _facade()._ensure_jobs_locked()
        configured = _facade()._jobs.get(jid)
        if configured is None:
            return {"success": False, "error": f"unknown employee cron job: {jid}"}
        if source == "cron" and (
            not configured.enabled
            or not _facade()._auto_cron_enabled()
        ):
            return {
                "success": False,
                "error_code": "employee_cron_disabled",
                "error": "定时员工已停用，不允许自动派发",
            }
        original_due = configured.next_run_at
        job = copy.deepcopy(configured)
        dependencies = _scheduled_dependencies(job)
        if job.next_run_at is None:
            job.next_run_at = _facade()._initial_scheduled_run(
                datetime.now(ZoneInfo(job.timezone or "UTC")), job.hour, job.minute, job.weekdays, job.monthdays
            )
        if source == "manual":
            job.next_run_at = _facade()._manual_daily_slot(
                job, datetime.now(ZoneInfo(job.timezone or "UTC"))
            )
    if source == "cron" and runtime_context is None:
        return _automatic_tick(
            job, configured, original_due, get_agent_run_repository(), dependencies, _discovery_candidates
        )
    started = datetime.now(UTC)
    ok, result, error = _facade()._execute_job_task(
        job,
        task=task,
        input_data=input_data,
        user_id=user_id,
        workspace_root=workspace_root,
        session_id=session_id,
        source=source,
        runtime_context=runtime_context,
    )
    finished = datetime.now(UTC)
    _facade()._apply_job_outcome(
        job,
        ok=ok,
        error=error,
        duration_ms=round((finished - started).total_seconds() * 1000, 1),
        finished=finished,
        result=result,
    )
    output = {"success": ok, "job": job.to_dict(), "result": result}
    if execution_result_pending_state(result):
        output["error_code"] = "employee_cron_pending_execution"
    if source == "manual" and result.get("deduplicated") is True:
        output["message"] = "当前定时轮次已存在，返回原任务回执；未启动新的执行"
    return output
