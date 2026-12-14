"""Daily triggers admit occurrences to the existing SQL task and execution queue.

An AgentTask identifies a tenant/owner/job/employee series. Its active AgentRun
is the frozen scheduled occurrence; the shared dispatcher owns all execution.
"""

from __future__ import annotations

import copy
import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from app.application.agent_orchestrator import AgentOrchestrator
from app.application.agent_orchestrator.run_audit_scope import child_result_state
from app.application.agent_orchestrator.run_models import AgentRun
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.run_state_dimensions import run_state_dimensions
from app.application.agent_orchestrator.task_context import apply_task_context
from app.application.agent_orchestrator.task_execution_sql_repository import (
    SQLAlchemyTaskExecutionRepository,
)
from app.application.agent_orchestrator.task_models import task_from_run
from app.application.agent_orchestrator.unified_task import (
    UnifiedTaskConflictError,
    _assert_reused_run_scope,
)
from app.application.agent_orchestrator.worker_repository import assert_shared_task_storage
from app.application.employee_runtime.scheduler_discovery import (
    CronDiscoveryCandidates,
    _candidate_rows,
)
from app.application.employee_runtime.scheduler_discovery import (
    discover_due_candidates as discover_due_candidates,
)
from app.domain.employee.registration_window import (
    registered_schedule_matches,
    weekdays_match,
    window_state,
)
from app.domain.task_lifecycle.adapters import AGENT_TERMINAL_STATES
from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest as canonical_hash
from app.domain.task_lifecycle.results import execution_result_outcome_unknown
from app.infrastructure.auth.agent_mod_scope import validate_actor_context
from app.utils.operational_errors import is_database_transaction_conflict

if TYPE_CHECKING:
    from app.application.employee_runtime.scheduler import EmployeeCronJob

SOURCE = "employee_cron"
_REGISTRATION_KEY = "employee_cron_registration"
_REGISTRATION_PREFIX = "identity:cron:"


def _series_task_id(tenant: Any, owner: Any, job_id: str, employee_id: str) -> str:
    return "employee_cron_" + canonical_hash([str(tenant), str(owner), job_id, employee_id])[:40]


def task_id(job: EmployeeCronJob, context: dict[str, Any]) -> str:
    return _series_task_id(
        context.get("tenant_id"), context.get("user_id"), job.job_id, job.employee_id
    )


def cron_task_correlation(run: AgentRun, context: dict[str, Any], plan: Any) -> bool:
    """Recognize the original host cron identity, never a caller's source flag."""
    occurrence = run.metadata.get("cron_occurrence")
    original = run.metadata.get("runtime_context") or {}
    task = run.metadata.get("task_context") or {}
    if (
        not isinstance(occurrence, dict)
        or set(occurrence) != {"job_id", "employee_id", "scheduled_for"}
        or not all(isinstance(value, str) and value for value in occurrence.values())
        or plan is None
        or plan.metadata.get("source") != SOURCE
        or len(plan.nodes) != 1
        or len(run.steps) != 1
    ):
        return False
    try:
        if datetime.fromisoformat(occurrence["scheduled_for"]).tzinfo is None:
            return False
    except ValueError:
        return False
    identity = _series_task_id(
        original.get("tenant_id"), run.user_id, occurrence["job_id"], occurrence["employee_id"]
    )
    key = canonical_hash([identity, occurrence["scheduled_for"]])
    node, step = plan.nodes[0], run.steps[0]
    return bool(
        original.get("source") == SOURCE
        and str(original.get("user_id")) == run.user_id
        and original.get("task_id") == task.get("task_id") == identity
        and plan.plan_id == run.plan_id == f"employee-cron-{key}"
        and original.get("turn_id") == original.get("idempotency_key") == key
        and (
            all(
                original.get(field) == context.get(field) == identity
                for field in ("conversation_id", "session_id")
            )
            or (
                run.metadata.get("management_cron_dispatch") == canonical_hash(node.params)
                and all(
                    not original.get(field) and not context.get(field)
                    for field in ("conversation_id", "session_id")
                )
            )
        )
        and (node.node_id, node.tool_id, node.action) == ("employee", "employee", "execute")
        and node.params.get("employee_id") == occurrence["employee_id"]
        and (step.node_id, step.tool_id, step.action, step.params)
        == (node.node_id, node.tool_id, node.action, node.params)
        and run.metadata.get("task_request_fingerprint") == canonical_hash(node.params)
    )


def _assert_context(context: dict[str, Any]) -> None:
    if validate_actor_context(context) is not None:
        raise UnifiedTaskConflictError("定时任务需要有效的原账号授权，不能使用请求中的身份声明")


def _assert_original(run: AgentRun, job: EmployeeCronJob, context: dict[str, Any]) -> None:
    saved = run.metadata.get("cron_occurrence") or {}
    if (
        saved.get("job_id") != job.job_id
        or saved.get("employee_id") != job.employee_id
        or (run.metadata.get("task_context") or {}).get("task_id") != task_id(job, context)
    ):
        raise UnifiedTaskConflictError("定时任务原执行的身份无法核验")
    _assert_reused_run_scope(
        run,
        user_id=str(context["user_id"]),
        tenant_id=str(context["tenant_id"]),
        runtime_context=context,
    )


def receipt(run: AgentRun, *, replay: bool) -> dict[str, Any]:
    state = child_result_state(run)
    return {
        "success": state == "completed",
        "execution_state": state,
        "run_id": run.run_id,
        "agent_run_id": run.run_id,
        "task_id": (run.metadata.get("task_context") or {}).get("task_id"),
        "scheduled_for": (run.metadata.get("cron_occurrence") or {}).get("scheduled_for"),
        "state_dimensions": run_state_dimensions(run),
        "deduplicated": replay,
        "retryable": False,
        "requires_reconciliation": state == "unknown",
        "final_output": copy.deepcopy(run.final_output),
    }


def read_occurrence(
    job: EmployeeCronJob,
    context: dict[str, Any],
    repository: SQLAlchemyAgentRunRepository,
) -> dict[str, Any] | None:
    """Read the exact series; reads never enqueue, resume, approve or execute."""
    _assert_context(context)
    run = _read_original(job, context, repository)
    if run is None:
        return None
    _assert_original(run, job, context)
    result = receipt(run, replay=True)
    if not _legacy_daily_run(run, job):
        result["requires_explicit_registration"] = True
    return result


def _occurrence_records(db, series, tenant, owner, slot):
    """Read the SQL task, execution and run for a single original UTC occurrence."""
    from app.db.models.agent import AgentRunRecord, AgentTaskExecutionRecord, AgentTaskRecord

    plan_id = f"employee-cron-{canonical_hash([series, slot])}"
    return (
        db.query(AgentRunRecord, AgentTaskExecutionRecord)
        .join(AgentTaskExecutionRecord, AgentTaskExecutionRecord.run_id == AgentRunRecord.run_id)
        .join(AgentTaskRecord, AgentTaskRecord.task_id == AgentTaskExecutionRecord.task_id)
        .filter(
            AgentTaskRecord.task_id == series,
            AgentTaskRecord.user_id == owner,
            AgentTaskRecord.tenant_id == tenant,
            AgentTaskRecord.source == SOURCE,
            AgentTaskExecutionRecord.user_id == owner,
            AgentTaskExecutionRecord.tenant_id == tenant,
            AgentRunRecord.user_id == owner,
            AgentRunRecord.plan_id == plan_id,
        )
        .limit(2)
        .all()
    )


def dependency_succeeded(
    job: EmployeeCronJob,
    context: dict[str, Any],
    repository: SQLAlchemyAgentRunRepository,
    scheduled_for: datetime,
) -> bool:
    """Verify the original settled run for this series and UTC slot, including past runs."""
    from app.application.workflow.workflow_types import plan_from_dict
    from app.domain.task_lifecycle.control import SessionBook

    _assert_context(context)
    if scheduled_for.tzinfo is None:
        return False
    series = task_id(job, context)
    slot = scheduled_for.astimezone(UTC).isoformat()
    tenant, owner = str(context["tenant_id"]), str(context["user_id"])
    with repository.transaction(read_only=True) as db:
        candidates = _occurrence_records(db, series, tenant, owner, slot)
        if len(candidates) != 1:
            return False
        record, execution = candidates[0]
        if (
            execution.state not in {"completed", "succeeded"}
            or not execution.finished_at
            or execution.lease_owner
            or execution.lease_expires_at
        ):
            return False
        run = repository._record_to_run(record)
        if run is None:
            return False
        _assert_original(run, job, context)
        registration = _registration_record(db, job, context)
        if registration is not None:
            _assert_registration_matches(
                registration,
                context,
                scheduled_for,
                _registration_generation(_registration_payload(registration)),
                job=job,
            )
        return (
            run.metadata["cron_occurrence"].get("scheduled_for") == slot
            and cron_task_correlation(
                run,
                run.metadata.get("runtime_context") or {},
                plan_from_dict(run.metadata.get("plan")),
            )
            and run.status == "completed"
            and child_result_state(run) == "completed"
            and run_state_dimensions(run)["verification_status"] == "passed"
            and not SessionBook(db).get("agent", tenant, run.run_id).get("effects")
        )


def _read_original(
    job: EmployeeCronJob,
    context: dict[str, Any],
    repository: SQLAlchemyAgentRunRepository,
) -> AgentRun | None:
    from app.db.models.agent import AgentRunRecord, AgentTaskRecord

    with repository.transaction(read_only=True) as db:
        row = (
            db.query(AgentTaskRecord, AgentRunRecord)
            .outerjoin(AgentRunRecord, AgentRunRecord.run_id == AgentTaskRecord.active_run_id)
            .filter(
                AgentTaskRecord.tenant_id == str(context["tenant_id"]),
                AgentTaskRecord.user_id == str(context["user_id"]),
                AgentTaskRecord.task_id == task_id(job, context),
            )
            .one_or_none()
        )
        if row is None:
            return None
        if row[1] is None:
            raise UnifiedTaskConflictError("定时任务的原运行不可用，不能重新派发")
        return repository._record_to_run(row[1])


def _candidate(
    job: EmployeeCronJob,
    *,
    task: str,
    payload: dict[str, Any],
    context: dict[str, Any],
    scheduled_for: datetime,
    repository: SQLAlchemyAgentRunRepository,
) -> AgentRun:
    from app.application.agent_orchestrator.tool_permission import actor_tool_denial
    from app.application.agent_orchestrator.tool_spec import validate_tool_call
    from app.application.workflow.workflow_types import PlanGraph, WorkflowNode

    if scheduled_for.tzinfo is None:
        raise UnifiedTaskConflictError("定时任务必须绑定有时区的计划时间")
    identifier = task_id(job, context)
    occurrence = {
        "job_id": job.job_id,
        "employee_id": job.employee_id,
        "scheduled_for": scheduled_for.astimezone(UTC).isoformat(),
    }
    key = canonical_hash([identifier, occurrence["scheduled_for"]])
    context = {
        **context,
        "source": SOURCE,
        "task_type": "employee",
        "task_id": identifier,
        "task_attempt": 1,
        "conversation_id": identifier,
        "session_id": identifier,
        "turn_id": key,
        "idempotency_key": key,
    }
    inputs = copy.deepcopy(payload)
    for reserved in (
        "session_id",
        "user_id",
        "tenant_id",
        "workspace_root",
        "_runtime_context",
        "runtime_context",
        "_actor_authorization",
        "_mod_authorization",
        "run_id",
        "agent_run_id",
        "task_id",
        "turn_id",
        "idempotency_key",
        "cron_job_id",
        "trigger",
    ):
        inputs.pop(reserved, None)
    from app.application.admin_control.duty_dispatch import (
        management_dispatch_target,
        platform_employee_actor,
    )

    managed = management_dispatch_target(job.employee_id) and platform_employee_actor(context)
    if managed:
        context.pop("session_id", None)
        context.pop("conversation_id", None)
    params = {"employee_id": job.employee_id, "task": task, "input": inputs}
    validation = validate_tool_call("employee", "execute", params)
    if not validation.ok or validation.spec is None:
        raise UnifiedTaskConflictError(validation.message or "定时员工动作未注册")
    spec = validation.spec
    if denial := actor_tool_denial(spec.tool_id, spec.action, context, params):
        raise UnifiedTaskConflictError(str(denial.get("message") or "定时员工动作未授权"))
    plan = PlanGraph(
        plan_id=f"employee-cron-{key}",
        intent=task,
        nodes=[
            WorkflowNode(
                node_id="employee",
                tool_id=spec.tool_id,
                action=spec.action,
                params=params,
                risk=spec.risk,
                idempotent=spec.idempotent,
            )
        ],
        risk_level=spec.risk,
        metadata={"source": SOURCE},
    )
    run = AgentOrchestrator(repository=repository).start_task_from_plan(
        user_id=str(context["user_id"]),
        message=task,
        plan=plan,
        runtime_context=context,
        persist=False,
    )
    if managed:
        run.metadata["management_cron_dispatch"] = canonical_hash(params)
    run.metadata["cron_occurrence"] = occurrence
    run.metadata["cron_weekdays"] = list(job.weekdays)
    run.metadata["cron_schedule_rule"] = job.schedule_rule
    if job.monthdays:
        run.metadata["cron_monthdays"] = list(job.monthdays)
        run.metadata["cron_monthly_rule"] = job.monthly_rule
    run.metadata["task_request_fingerprint"] = canonical_hash(params)
    return run


def submit_occurrence(
    job: EmployeeCronJob,
    *,
    task: str,
    payload: dict[str, Any],
    context: dict[str, Any],
    scheduled_for: datetime,
    repository: SQLAlchemyAgentRunRepository,
    queue: SQLAlchemyTaskExecutionRepository,
    automatic: bool = False,
    registration_generation: str = "",
) -> dict[str, Any]:
    """Atomically fence the preceding occurrence before publishing its successor."""
    from sqlalchemy.exc import OperationalError

    _assert_context(context)
    if scheduled_for.tzinfo is None or not job.accepts_slot(scheduled_for):
        raise UnifiedTaskConflictError("定时轮次不符合已配置的星期或月内日期范围")
    assert_shared_task_storage(repository, queue)
    candidate = _candidate(
        job,
        task=task,
        payload=payload,
        context=context,
        scheduled_for=scheduled_for,
        repository=repository,
    )
    observed = _read_original(job, context, repository)
    if observed is not None:
        _assert_original(observed, job, context)
        if automatic and (
            observed.metadata["cron_occurrence"]["scheduled_for"]
            == candidate.metadata["cron_occurrence"]["scheduled_for"]
        ):
            return receipt(observed, replay=True)
        _assert_same_slot_input(observed, candidate)
        if child_result_state(observed) not in AGENT_TERMINAL_STATES:
            return receipt(observed, replay=True)
    try:
        return _publish_occurrence(
            job,
            context,
            candidate,
            scheduled_for,
            repository,
            queue,
            automatic=automatic,
            registration_generation=registration_generation,
        )
    except OperationalError as exc:
        if is_database_transaction_conflict(exc):
            # Do not replay an occurrence or create another run after contention.
            # Reconcile the original task through its existing authoritative path.
            raise UnifiedTaskConflictError("原定时任务正在变更，请读取原任务后再处理") from exc
        raise


def _assert_same_slot_input(original: AgentRun, candidate: AgentRun) -> bool:
    previous = datetime.fromisoformat(original.metadata["cron_occurrence"]["scheduled_for"])
    following = datetime.fromisoformat(candidate.metadata["cron_occurrence"]["scheduled_for"])
    same_slot = previous == following
    if same_slot and original.metadata.get("task_request_fingerprint") != candidate.metadata.get(
        "task_request_fingerprint"
    ):
        raise UnifiedTaskConflictError("原定时轮次已绑定不同输入，未再次执行")
    return same_slot


def _legacy_daily_run(run: AgentRun, job: EmployeeCronJob) -> bool:
    """Infer daily opt-in only from an unchanged, digest-bound daily occurrence."""
    daily = (1, 2, 3, 4, 5, 6, 7)
    return (
        not job.monthdays
        and job.weekdays == daily
        and "cron_monthdays" not in run.metadata
        and "cron_monthly_rule" not in run.metadata
        and weekdays_match(run.metadata.get("cron_weekdays", list(daily)), daily)
        and run.metadata.get("cron_schedule_rule") == job.schedule_rule
    )


def _publish_occurrence(
    job: EmployeeCronJob,
    context: dict[str, Any],
    candidate: AgentRun,
    scheduled_for: datetime,
    repository: SQLAlchemyAgentRunRepository,
    queue: SQLAlchemyTaskExecutionRepository,
    *,
    automatic: bool = False,
    registration_generation: str = "",
) -> dict[str, Any]:
    from app.db.models.agent import AgentRunRecord, AgentTaskExecutionRecord, AgentTaskRecord
    from app.domain.task_lifecycle.control import SessionBook

    descriptor = task_from_run(candidate)
    with repository.transaction() as db:
        dialect = db.get_bind().dialect.name
        if dialect == "sqlite":
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        if automatic:
            if dialect == "postgresql":
                from app.domain.shared_services.user_preference_service import (
                    _lock_preference_write,
                )

                _lock_preference_write(
                    db,
                    _REGISTRATION_PREFIX + task_id(job, context),
                    _REGISTRATION_KEY,
                )
            registration = _registration_record(db, job, context, lock=True)
            if registration is not None:
                _assert_registration_matches(
                    registration,
                    context,
                    scheduled_for,
                    registration_generation,
                    job=job,
                    new_admission=True,
                )
        query = db.query(AgentTaskRecord).filter_by(
            tenant_id=descriptor.tenant_id,
            user_id=descriptor.user_id,
            task_id=descriptor.task_id,
        )
        observed = query.one_or_none()
        original_id = str(observed.active_run_id or "") if observed is not None else ""
        if (
            automatic
            and registration is None
            and (
                registration_generation
                or not original_id
                or job.monthdays
                or job.weekdays != (1, 2, 3, 4, 5, 6, 7)
            )
        ):
            raise UnifiedTaskConflictError("首次或受限星期、月内日期自动执行需要账号明确登记")
        # Existing approval and worker transactions use different lock orders.
        # On PostgreSQL these bounded admission locks never wait on that graph;
        # contention rolls the whole attempt back, preserving the original run.
        original = execution = None
        if original_id:
            saved = (
                db.query(AgentRunRecord)
                .filter_by(run_id=original_id)
                .with_for_update(nowait=True)
                .one_or_none()
            )
            original = repository._record_to_run(saved) if saved is not None else None
            execution = (
                db.query(AgentTaskExecutionRecord)
                .filter_by(run_id=original_id)
                .with_for_update(nowait=True)
                .one_or_none()
            )
            locked = query.populate_existing().with_for_update(nowait=True).one()
            if str(locked.active_run_id or "") != original_id:
                raise UnifiedTaskConflictError("定时任务已由另一调度者推进，请读取原任务")
        else:
            locked = repository._lock_task_record(db, descriptor)
            saved = db.get(AgentRunRecord, locked.active_run_id)
            original = repository._record_to_run(saved) if saved is not None else None
        if original is not None:
            _assert_original(original, job, context)
            if automatic and registration is None and not _legacy_daily_run(original, job):
                raise UnifiedTaskConflictError("星期或月内日期范围已变更，需要账号重新登记")
            if automatic and (
                original.metadata["cron_occurrence"]["scheduled_for"]
                == candidate.metadata["cron_occurrence"]["scheduled_for"]
            ):
                return receipt(original, replay=True)
            same_slot = _assert_same_slot_input(original, candidate)
            previous = datetime.fromisoformat(original.metadata["cron_occurrence"]["scheduled_for"])
            body = SessionBook(db).get("agent", descriptor.tenant_id, original.run_id)
            queue_stopped = execution is not None and (
                (
                    str(execution.run_id),
                    str(execution.task_id),
                    str(execution.user_id),
                    str(execution.tenant_id),
                )
                == (original.run_id, descriptor.task_id, descriptor.user_id, descriptor.tenant_id)
                and str(execution.state) in AGENT_TERMINAL_STATES
                and not execution.lease_owner
                and not execution.lease_expires_at
                and bool(execution.finished_at)
            )
            if (
                not original_id
                or same_slot
                or previous >= scheduled_for
                or original.status not in AGENT_TERMINAL_STATES
                or child_result_state(original) not in AGENT_TERMINAL_STATES
                or execution_result_outcome_unknown(original.final_output)
                or body.get("effects")
                or not queue_stopped
            ):
                return receipt(original, replay=True)
            candidate.metadata["runtime_context"]["task_attempt"] = int(locked.attempt) + 1
            apply_task_context(candidate, candidate.metadata["runtime_context"])
        elif original_id or str(locked.active_run_id or "") != candidate.run_id:
            raise UnifiedTaskConflictError("原定时执行缺失，不能用新轮次替代")
        if automatic and registration is not None:
            for kind in ("failure", "result"):
                grant = _registration_payload(registration).get(f"{kind}_notice_grant")
                if grant:
                    candidate.metadata[f"cron_{kind}_notice_grant"] = {
                        "registration_generation": registration_generation,
                        "grant": grant,
                    }
        repository.save_in_session(db, candidate)
        if candidate.status == "queued":
            queue.enqueue_in_session(db, candidate, requested_by=str(context["user_id"]))
        elif candidate.status == "waiting_user":
            queue.enqueue_waiting_approval_in_session(
                db,
                candidate,
                requested_by=str(context["user_id"]),
                approver=str(context["user_id"]),
            )
        if candidate.metadata.get("cron_result_notice_grant"):
            from app.application.employee_runtime.scheduler_failure_notice import (
                mark_result_notice_pending,
            )

            mark_result_notice_pending(db, candidate)
    return receipt(candidate, replay=False)


def occurrence_stats(
    job: EmployeeCronJob, context: dict[str, Any], repository: SQLAlchemyAgentRunRepository
) -> dict[str, Any]:
    """Project counters from the existing tenant-owned queue, never global cron memory."""
    from sqlalchemy import func

    from app.db.models.agent import AgentTaskExecutionRecord

    _assert_context(context)
    with repository.transaction(read_only=True) as db:
        rows = (
            db.query(
                AgentTaskExecutionRecord.state,
                func.count(),
                func.max(AgentTaskExecutionRecord.created_at),
            )
            .filter_by(
                task_id=task_id(job, context),
                user_id=str(context["user_id"]),
                tenant_id=str(context["tenant_id"]),
            )
            .group_by(AgentTaskExecutionRecord.state)
            .all()
        )
    return {
        "runs_total": sum(row[1] for row in rows),
        "success_count": sum(row[1] for row in rows if row[0] in {"succeeded", "completed"}),
        "failure_count": sum(
            row[1] for row in rows if row[0] in {"failed", "timed_out", "rejected", "cancelled"}
        ),
        "last_run_at": max((row[2] for row in rows if row[2]), default=None),
    }


def renew_registered_context(context: dict[str, Any]) -> dict[str, Any]:
    """Renew only an already registered scope with a matching current live session."""
    from app.application.agent_orchestrator.approval_grant import authorization_scope_hash
    from app.db import HostSessionLocal
    from app.db.models.user import Session
    from app.infrastructure.auth.agent_mod_scope import (
        AgentModAuthorizationError,
        actor_binding_is_sealed,
        bind_agent_actor_scope,
        bind_agent_mod_scope,
        validate_actor_context,
    )
    from app.utils.operational_errors import RECOVERABLE_ERRORS

    if validate_actor_context(context) is None:
        return context
    previous = context.get("_actor_authorization")
    if (
        not isinstance(previous, dict)
        or not actor_binding_is_sealed(previous)
        or "_credential_authorization" in context
    ):
        return context
    if str(previous.get("user_id")) != str(context.get("user_id")):
        return context
    try:
        with HostSessionLocal() as db:
            candidates = [
                row.session_id
                for row in db.query(Session)
                .filter_by(user_id=int(context["user_id"]))
                .order_by(Session.id.desc())
                .limit(20)
            ]
        original_scope = authorization_scope_hash(context)
        mod_id = str(previous.get("mod_id") or "")
        for sid in candidates:
            try:
                renewed = {
                    **context,
                    "_actor_authorization": bind_agent_actor_scope(
                        session_id=sid,
                        user_id=str(context["user_id"]),
                        execution_tenant_id=str(context["tenant_id"]),
                        mod_id=mod_id,
                    ),
                }
                if mod_id:
                    renewed["_mod_authorization"] = bind_agent_mod_scope(
                        session_id=sid,
                        user_id=str(context["user_id"]),
                        mod_id=mod_id,
                    )
                if (
                    authorization_scope_hash(renewed) == original_scope
                    and validate_actor_context(renewed) is None
                ):
                    return renewed
            except (AgentModAuthorizationError, *RECOVERABLE_ERRORS):
                continue
    except RECOVERABLE_ERRORS:
        return context
    return context


def _registration_record(db, job: EmployeeCronJob, context: dict[str, Any], *, lock: bool = False):
    from app.db.models import UserPreference

    owner = _REGISTRATION_PREFIX + task_id(job, context)
    query = db.query(UserPreference).filter_by(user_id=owner, preference_key=_REGISTRATION_KEY)
    return (query.with_for_update(nowait=True) if lock else query).one_or_none()


def _registration_payload(row) -> dict[str, Any]:
    try:
        item = json.loads(row.preference_value) if row is not None else {}
        return item if isinstance(item, dict) else {}
    except (TypeError, ValueError, RecursionError):
        return {}


def _registration_generation(record: dict[str, Any]) -> str:
    return str(
        record.get("generation")
        or canonical_hash([record.get("registered_at"), record.get("scope_hash")])
    )


def _assert_registration_matches(
    row,
    context: dict[str, Any],
    scheduled_for: datetime,
    generation: str,
    *,
    job: EmployeeCronJob,
    new_admission: bool = False,
) -> None:
    from app.application.agent_orchestrator.approval_grant import authorization_scope_hash

    record = _registration_payload(row)
    try:
        valid = (
            record.get("enabled") is True
            and registered_schedule_matches(record, job)
            and window_state(record, scheduled_for) == "active"
            and (not new_admission or window_state(record, datetime.now(UTC)) == "active")
            and bool(generation)
            and _registration_generation(record) == generation
            and record.get("scope_hash") == authorization_scope_hash(context)
            and datetime.fromisoformat(record["registered_at"]) <= scheduled_for
        )
    except (TypeError, ValueError, KeyError):
        valid = False
    if not valid:
        raise UnifiedTaskConflictError("定时登记已停用、尚未到期或授权范围发生变化")


def registration_details(job, context, repository):
    _assert_context(context)
    with repository.transaction(read_only=True) as db:
        row = _registration_record(db, job, context)
        if row is None:
            return {}
        record = _registration_payload(row)
        enabled = record.get("enabled") is True and registered_schedule_matches(record, job)
        return {
            "registration_enabled": enabled,
            "notify_on_execution_failure": enabled and bool(record.get("failure_notice_grant")),
            "notify_on_result_ready": enabled and bool(record.get("result_notice_grant")),
            "effective_start": record.get("effective_start"),
            "effective_end": record.get("effective_end"),
            "registration_status": (
                window_state(record, datetime.now(UTC))
                if enabled
                else "confirmation_required"
                if record.get("enabled") is True
                else "disabled"
            ),
        }


def registration_enabled(job, context, repository):
    return registration_details(job, context, repository).get("registration_enabled")


def set_registration(
    job: EmployeeCronJob,
    context: dict[str, Any],
    *,
    enabled: bool,
    repository: SQLAlchemyAgentRunRepository,
    window: dict | None = None,
    notify_on_execution_failure: bool | None = None,
    notify_on_result_ready: bool | None = None,
) -> None:
    from app.application.employee_runtime.scheduler_registration import set_registration as persist

    persist(
        job,
        context,
        enabled=enabled,
        repository=repository,
        window=window,
        notify_on_execution_failure=notify_on_execution_failure,
        notify_on_result_ready=notify_on_result_ready,
    )


def registered_contexts(
    job: EmployeeCronJob,
    repository: SQLAlchemyAgentRunRepository,
    candidates: CronDiscoveryCandidates | None = None,
) -> list[dict[str, Any]]:
    """Recover server-admitted owners, never an owner named in a pack manifest."""
    from app.db.models import UserPreference
    from app.db.models.agent import AgentRunRecord, AgentTaskRecord

    with repository.transaction(read_only=True) as db:
        registrations = {}
        contexts = []
        if candidates is not None and candidates.repository is not repository:
            candidates = None
        preferences = db.query(UserPreference).filter_by(preference_key=_REGISTRATION_KEY)
        for row in _candidate_rows(
            preferences, UserPreference.id, candidates.registrations if candidates else None
        ):
            if not row.user_id.startswith(_REGISTRATION_PREFIX):
                continue
            item = _registration_payload(row)
            registrations[row.user_id] = item
            if item.get("job_id") != job.job_id or item.get("employee_id") != job.employee_id:
                continue
            if (
                item.get("enabled") is True
                and job.next_run_at is not None
                and registered_schedule_matches(item, job)
                and window_state(item, job.next_run_at) == "active"
                and window_state(item, datetime.now(UTC)) == "active"
            ):
                context = item.get("context")
                try:
                    matches = (
                        isinstance(context, dict)
                        and row.user_id == _REGISTRATION_PREFIX + task_id(job, context)
                        and datetime.fromisoformat(item["registered_at"]) <= job.next_run_at
                    )
                except (TypeError, ValueError, KeyError):
                    matches = False
                if matches:
                    contexts.append(
                        {
                            **copy.deepcopy(context),
                            "_cron_registration_generation": _registration_generation(item),
                        }
                    )
        records = (
            db.query(AgentRunRecord, AgentTaskRecord.tenant_id)
            .join(AgentTaskRecord, AgentTaskRecord.active_run_id == AgentRunRecord.run_id)
            .filter(
                AgentTaskRecord.source == SOURCE,
                AgentTaskRecord.user_id == AgentRunRecord.user_id,
            )
        )
        legacy = []
        recheck_legacy = False
        if candidates:
            # Read current enrollment presence in the same statement as the active run.
            # The final publish still locks and validates the individual owner enrollment.
            records = records.add_columns(preferences.exists())
        for row in _candidate_rows(
            records, AgentTaskRecord.id, candidates.tasks if candidates else None
        ):
            if candidates:
                record, tenant_id, has_enrollments = row
                recheck_legacy |= has_enrollments
            else:
                record, tenant_id = row
            run = repository._record_to_run(
                record,
                metadata_match=(
                    "cron_occurrence",
                    {"job_id": job.job_id, "employee_id": job.employee_id},
                ),
            )
            if run is None:
                continue
            occurrence = run.metadata.get("cron_occurrence")
            context = run.metadata.get("runtime_context")
            if (
                not isinstance(occurrence, dict)
                or occurrence.get("job_id") != job.job_id
                or occurrence.get("employee_id") != job.employee_id
                or not isinstance(context, dict)
                or not run.user_id
                or run.user_id != record.user_id
                or str(context.get("user_id") or "") != run.user_id
                or str(context.get("tenant_id") or "") != tenant_id
                or not _legacy_daily_run(run, job)
            ):
                continue
            owner = _REGISTRATION_PREFIX + task_id(job, context)
            if owner not in registrations:
                legacy.append((owner, context))
        if recheck_legacy and legacy:
            # A new opt-out after discovery must suppress the old run. Check the
            # current owner keys in batches rather than opening a query per owner.
            keys = list({owner for owner, _ in legacy})
            current = db.query(UserPreference.user_id).filter_by(preference_key=_REGISTRATION_KEY)
            blocked = {owner for (owner,) in _candidate_rows(current, UserPreference.user_id, keys)}
        else:
            blocked = set()
        contexts.extend(copy.deepcopy(context) for owner, context in legacy if owner not in blocked)
        return contexts
