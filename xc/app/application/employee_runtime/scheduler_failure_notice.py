"""Project an opted-in original cron failure to its current owner's existing inbox."""

from __future__ import annotations

import json
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.application.agent_orchestrator.run_models import AgentRun
from app.application.agent_orchestrator.task_execution_models import same_execution_run
from app.application.employee_runtime import scheduler
from app.application.employee_runtime import scheduler_canonical as cron
from app.application.workflow.workflow_types import plan_from_dict
from app.db.models import NeuroEventLog
from app.db.models.agent import AgentRunRecord, AgentTaskExecutionRecord
from app.db.models.mobile_notification import MobileNotificationOutbox, notification_recipient_scope
from app.db.models.task_lifecycle import TaskLifecycleRecord
from app.db.models.user import Session as UserSession
from app.db.models.user import User
from app.domain.employee.cron_failure_notice import failure_receipt_key, result_receipt_key
from app.domain.shared_services.user_preference_service import _lock_preference_write
from app.domain.task_lifecycle.adapters import canonical_execution_state
from app.domain.task_lifecycle.control import SessionBook, TaskLifecycleError
from app.infrastructure.auth.agent_mod_scope import AgentModAuthorizationError, _bound_actor
from app.utils.operational_errors import is_database_transaction_conflict
from app.utils.time import utc_now_naive

_MARKER = "cron_failure_notice_grant"
_RESULT_MARKER = "cron_result_notice_grant"


class _NoticeRevoked(ValueError):
    """This original enrollment no longer permits a result notice."""


def mark_result_notice_pending(db: Session, run: AgentRun) -> None:
    """Freeze the new opted-in occurrence in the original admission transaction."""
    queue = db.get(AgentTaskExecutionRecord, run.run_id)
    if queue is None or not same_execution_run(run, queue):
        raise cron.UnifiedTaskConflictError("原定时通知缺少对应执行队列")
    queue.result_notice_pending = True


def _begin_notice_write(db: Session, enrollment: str | None = None) -> None:
    """Bound observer lock acquisition without changing foreground writes."""
    connection = db.connection()
    if connection.dialect.name == "postgresql":
        # lock_timeout is per lock, in milliseconds. Zero means unlimited.
        budget = int(
            connection.exec_driver_sql(
                "SELECT setting FROM pg_settings WHERE name = 'lock_timeout'"
            ).scalar_one()
        )
        if budget == 0 or budget > 50:
            connection.exec_driver_sql("SET LOCAL lock_timeout = '50ms'")
    if connection.dialect.name != "sqlite":
        if enrollment is not None:
            _lock_preference_write(db, enrollment, cron._REGISTRATION_KEY)
        return

    budget = int(connection.exec_driver_sql("PRAGMA busy_timeout").scalar_one())
    try:
        if budget > 50:
            connection.exec_driver_sql("PRAGMA busy_timeout=50")
        if enrollment is None:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        else:
            _lock_preference_write(db, enrollment, cron._REGISTRATION_KEY)
    finally:
        if budget > 50:
            connection.exec_driver_sql(f"PRAGMA busy_timeout={budget}")


def _forget_result_notice(repository, snapshot):
    context = snapshot.metadata.get("runtime_context")
    if not isinstance(context, dict):
        return
    with repository.transaction() as db:
        _begin_notice_write(db)
        queue = db.get(AgentTaskExecutionRecord, snapshot.run_id, with_for_update={"nowait": True})
        if (
            queue is not None
            and queue.user_id == snapshot.user_id
            and queue.tenant_id == str(context.get("tenant_id") or "")
        ):
            # A notification projection is not execution, verification or read state.
            queue.result_notice_pending = False


def _matches_occurrence(run, context):
    # Decode only the persisted snapshot here. A malformed graph or binding
    # cannot prove revocation, so leave the original pending bit untouched.
    if not isinstance(context, dict):
        return False
    try:
        plan = plan_from_dict(run.metadata.get("plan"))
        return cron.cron_task_correlation(run, context, plan)
    except (AttributeError, TypeError, ValueError, OverflowError, RecursionError):
        return False


def _has_text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _project(repository, snapshot, *, result_ready=False):
    def reject():
        if result_ready:
            raise _NoticeRevoked()
        return False

    marker = _RESULT_MARKER if result_ready else _MARKER
    occurrence = snapshot.metadata.get("cron_occurrence")
    grant = snapshot.metadata.get(marker)
    if (
        not isinstance(occurrence, dict)
        or not isinstance(grant, dict)
        or not _has_text(grant.get("grant"))
        or not _has_text(grant.get("registration_generation"))
    ):
        # Damaged admission evidence proves neither eligibility nor withdrawal.
        # Leave the existing marker for a later scan of this same occurrence.
        return False
    original = snapshot.metadata.get("runtime_context")
    if not _matches_occurrence(snapshot, original):
        return False
    with scheduler._lock:
        scheduler._ensure_jobs_locked()
        job = scheduler._jobs.get(occurrence.get("job_id"))
        if job is None or not job.enabled or job.employee_id != occurrence.get("employee_id"):
            return reject()
    with repository.transaction() as db:
        # Revocation and opting in share this exact enrollment fence. A failure
        # predating this grant can never become eligible by a later enrollment.
        _begin_notice_write(db, cron._REGISTRATION_PREFIX + cron.task_id(job, original))
        registration = cron._registration_record(db, job, original, lock=True)
        saved = cron._registration_payload(registration)
        if registration is not None and type(saved.get("enabled")) is not bool:
            return False
        grant_field = "result_notice_grant" if result_ready else "failure_notice_grant"
        if not saved.get("enabled") or grant_field not in saved:
            return reject()
        # Opting out removes the key. A present but unreadable value is not
        # the same as an opt-out or a new enrollment.
        if not _has_text(saved[grant_field]):
            return False
        if saved[grant_field] != grant["grant"]:
            return reject()
        registered = saved.get("context")
        if not isinstance(registered, dict) or not isinstance(
            registered.get("_actor_authorization"), dict
        ):
            # An unreadable enrollment is not a confirmed withdrawal.
            return False
        # A damaged timestamp cannot prove revocation of the original grant.
        try:
            registered_at = datetime.fromisoformat(saved["registered_at"])
            if registered_at.utcoffset() is None:
                return False
        except (KeyError, TypeError, ValueError):
            return False
        context = cron.renew_registered_context(registered)
        cron._assert_registration_matches(
            registration,
            context,
            datetime.fromisoformat(occurrence["scheduled_for"]),
            grant.get("registration_generation", ""),
            job=job,
            new_admission=not result_ready,
        )
        owner = db.get(User, int(snapshot.user_id), with_for_update=True)
        session_id = (context.get("_actor_authorization") or {}).get("session_row_id")
        if (
            type(session_id) is not int
            or db.get(UserSession, session_id, with_for_update=True) is None
        ):
            return reject()
        actor = _bound_actor(context, session=db)
        scope = notification_recipient_scope(owner)
        if str(actor.id) != snapshot.user_id or scope != "tenant:" + str(original.get("tenant_id")):
            return reject()
        queue = db.get(AgentTaskExecutionRecord, snapshot.run_id, with_for_update={"nowait": True})
        record = db.get(AgentRunRecord, snapshot.run_id, with_for_update={"nowait": True})
        run = repository._record_to_run(record) if record else None
        if run is None or not _matches_occurrence(run, original):
            return False
        if run.metadata.get(marker) != grant or run.metadata.get("cron_occurrence") != occurrence:
            # The source changed between the snapshot and the locked read.
            return False
        if (
            queue is None
            or not same_execution_run(run, queue)
            or record.user_id != run.user_id
            or run.status != record.status
            or (result_ready and not queue.result_notice_pending)
        ):
            return reject()
        # Includes original identity binding and live permission for each original tool.
        cron._assert_original(run, job, context)
        # A missing or contested lifecycle receipt is not evidence of settled effects.
        # Keep the row locked through the single outbox and audit commit.
        key = ("agent", str(queue.tenant_id), run.run_id)
        row = db.get(TaskLifecycleRecord, key, with_for_update={"nowait": True})
        if row is None:
            return False
        try:
            body = SessionBook.decode_body(row.body_json, strict=True)
        except TaskLifecycleError:
            return False
        history = body.get("history")
        if (
            not history
            or not isinstance(history[-1], dict)
            or canonical_execution_state(history[-1].get("to"))
            != canonical_execution_state(queue.state)
            or "effects" not in body
        ):
            return False
        facts = {
            "queue": queue,
            "run": run,
            "result_state": cron.child_result_state(run),
            "open_effects": body["effects"],
            "recipient_scope": scope,
        }
        receipt = (
            result_receipt_key(
                **facts, verification_state=cron.run_state_dimensions(run)["verification_status"]
            )
            if result_ready
            else failure_receipt_key(**facts)
        )
        if receipt is None:
            return False
        if db.query(NeuroEventLog.id).filter_by(audit_key=receipt).first() is not None:
            if result_ready:
                queue.result_notice_pending = False
            return False
        display = {"task_id": queue.task_id, "run_id": run.run_id}
        notice = MobileNotificationOutbox(
            user_id=owner.id,
            recipient_scope=scope,
            channel="employee_cron",
            route="",
            title="定时任务结果已就绪" if result_ready else "定时任务执行失败",
            body="请打开任务工作区查看本次已核验结果。"
            if result_ready
            else "请打开任务工作区核对本次执行。",
            data_json=json.dumps(display),
        )
        db.add(notice)
        db.flush()
        db.add(
            NeuroEventLog(
                created_at=utc_now_naive(),
                domain="employee_cron_execution",
                source="employee_scheduler",
                event_type="cron.execution.result_notice_queued"
                if result_ready
                else "cron.execution.failure_notice_queued",
                correlation_id=receipt,
                audit_key=receipt,
                side_effect="queued",
                payload=json.dumps(
                    {
                        **display,
                        "notification_id": notice.id,
                        "execution_count": queue.execution_count,
                    }
                ),
            )
        )
        if result_ready:
            queue.result_notice_pending = False
    return True


def reconcile_cron_failure_notices(*, repository, stopped, cursor):
    if stopped():
        return 0
    with repository.transaction(read_only=True) as db:
        rows = list(
            db.scalars(
                select(AgentRunRecord.run_id)
                .where(
                    AgentRunRecord.status == "failed",
                    AgentRunRecord.plan_id.startswith("employee-cron-"),
                    AgentRunRecord.run_id > cursor.get("after", ""),
                )
                .order_by(AgentRunRecord.run_id)
                .limit(8)
            )
        )
    if not rows:
        cursor.pop("after", None)
    queued = 0
    for run_id in rows:
        if stopped():
            break
        cursor["after"] = run_id
        run = repository.get(run_id)
        if run is None or run.status != "failed":
            continue
        try:
            queued += _project(repository, run)
        except OperationalError as error:
            # A busy failure notice must not starve later results. The next
            # cursor pass rechecks the original occurrence and its grant.
            if not is_database_transaction_conflict(error):
                raise
            continue
        except (AgentModAuthorizationError, cron.UnifiedTaskConflictError):
            # An expired/revoked grant or changed enrollment cannot emit a notice.
            continue
    return queued + _reconcile_result_notices(repository=repository, stopped=stopped, cursor=cursor)


def _reconcile_result_notices(*, repository, stopped, cursor):
    if stopped():
        return 0
    with repository.transaction(read_only=True) as db:
        rows = list(
            db.scalars(
                select(AgentTaskExecutionRecord.run_id)
                .where(
                    AgentTaskExecutionRecord.result_notice_pending.is_(True),
                    AgentTaskExecutionRecord.state.in_(("completed", "succeeded")),
                    AgentTaskExecutionRecord.run_id > cursor.get("result_after", ""),
                )
                .order_by(AgentTaskExecutionRecord.run_id)
                .limit(8)
            )
        )
    if not rows:
        cursor.pop("result_after", None)
    queued = 0
    for run_id in rows:
        if stopped():
            break
        cursor["result_after"] = run_id
        run = repository.get(run_id)
        if run is None:
            continue
        try:
            try:
                queued += _project(repository, run, result_ready=True)
            except (_NoticeRevoked, AgentModAuthorizationError, cron.UnifiedTaskConflictError):
                _forget_result_notice(repository, run)
        except OperationalError as error:
            if not is_database_transaction_conflict(error):
                raise
            # The failed transaction has rolled back. Keep the original pending
            # marker for the next bounded observer pass; never replay execution.
            continue
    return queued
