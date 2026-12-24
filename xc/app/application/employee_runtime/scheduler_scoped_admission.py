"""Scoped pre-admission observations and notices on the existing host SQL transaction."""
from __future__ import annotations

import json
import logging
from datetime import UTC, datetime

from app.application.agent_orchestrator.approval_grant import authorization_scope_hash
from app.application.employee_runtime import scheduler_canonical as cron
from app.application.employee_runtime.scheduler_admission import ALERT_INTERVAL
from app.application.workflow.workflow_types import plan_from_dict
from app.db.models import NeuroEventLog
from app.db.models.mobile_notification import MobileNotificationOutbox, notification_recipient_scope
from app.db.models.user import User
from app.domain.employee.registration_window import registered_schedule_matches
from app.domain.shared_services.user_preference_service import _lock_preference_write
from app.utils.operational_errors import BOUNDARY_ERRORS
from app.utils.time import utc_now_naive

logger = logging.getLogger(__name__)
_SOURCE = "employee_scheduler"
_DOMAIN = "employee_cron_admission"


def _identity(job, context):
    return cron.canonical_hash([cron.task_id(job, context), authorization_scope_hash(context)])


def _history(db, key):
    return (db.query(NeuroEventLog)
            .filter_by(domain=_DOMAIN, source=_SOURCE, correlation_id=key)
            .order_by(NeuroEventLog.id.desc()))


_PUBLIC_FIELDS = ("status", "reason", "scheduled_for", "first_seen_at", "last_seen_at", "notification_id")


def scoped_status(job, context, repository, *, include_history=False):
    """Only expose this caller's enrollment; old receipts stay in the audit history."""
    cron._assert_context(context)
    with repository.transaction(read_only=True) as db:
        query = _history(db, _identity(job, context))
        rows = query.limit(10 if include_history else 1).all()
        if not rows:
            return None
        data = json.loads(rows[0].payload)
        registration = cron._registration_payload(cron._registration_record(db, job, context))
        if (registration.get("enabled") is not True
                or not registered_schedule_matches(registration, job)
                or registration.get("scope_hash") != authorization_scope_hash(context)
                or data["generation"] != cron._registration_generation(registration)):
            return None
        result = {key: data[key] for key in _PUBLIC_FIELDS}
        if include_history:
            history = (json.loads(row.payload) for row in rows)
            result["history"] = [{key: item[key] for key in _PUBLIC_FIELDS}
                                 for item in history if item["generation"] == data["generation"]]
        return result


def _original_run(db, job, context, repository, slot):
    series = cron.task_id(job, context)
    owner, tenant = str(context["user_id"]), str(context["tenant_id"])
    records = cron._occurrence_records(db, series, tenant, owner, slot)
    if len(records) > 1:
        raise ValueError("Ambiguous original cron occurrence")
    if not records:
        return None
    run = repository._record_to_run(records[0][0])
    if run is None:
        return None
    cron._assert_original(run, job, context)
    if run.metadata["cron_occurrence"]["scheduled_for"] != slot or not cron.cron_task_correlation(
        run, run.metadata.get("runtime_context") or {}, plan_from_dict(run.metadata.get("plan")),
    ):
        raise ValueError("Invalid original cron occurrence")
    return run.run_id


def observe_scoped(job, context, generation, repository, slot, *, failure: str | None):
    """Atomically queue a minimal original-account notice and append its audit receipt."""
    try:
        cron._assert_context(context)
        key = _identity(job, context)
        if not failure:
            with repository.transaction(read_only=True) as db:
                latest = _history(db, key).first()
                if latest is None or latest.side_effect != "pending":
                    return "unchanged"
        with repository.transaction() as db:
            # Serialize with renewal/revocation as well as concurrent ticks.
            _lock_preference_write(db, cron._REGISTRATION_PREFIX + cron.task_id(job, context),
                                   cron._REGISTRATION_KEY)
            registration = cron._registration_record(db, job, context, lock=True)
            if registration is None:
                # Legacy inferred registrations have no explicit notice enrollment.
                return "no_registration"
            cron._assert_registration_matches(registration, context, slot, generation, job=job)
            recipient = db.get(User, int(context["user_id"]))
            scope = notification_recipient_scope(recipient)
            if not recipient or not recipient.is_active or scope != "tenant:" + str(context["tenant_id"]):
                return "scope_unavailable"
            current = _history(db, key).first()
            previous = json.loads(current.payload) if current is not None else {}
            pending = previous.get("status") == "pending" and previous.get("generation") == generation
            due = previous["scheduled_for"] if pending else slot.astimezone(UTC).isoformat()
            run_id = _original_run(db, job, context, repository, due)
            if (run_id and not pending) or (not failure and not run_id):
                return "unchanged"
            status = "admitted" if run_id else "pending"
            now = datetime.now(UTC)
            last_notice = previous.get("last_notice_at") if pending else None
            notice_id = previous.get("notification_id") if pending else None
            if status == "pending" and (not last_notice or now - datetime.fromisoformat(last_notice) >= ALERT_INTERVAL):
                notice = MobileNotificationOutbox(user_id=recipient.id, recipient_scope=scope,
                    title="定时任务待核对", body="有定时任务尚未入账，请用原账号查看任务状态。",
                    channel="employee_cron", route="", data_json="{}")
                db.add(notice)
                db.flush()
                notice_id, last_notice = notice.id, now.isoformat()
            data = {"status": status, "reason": "original_run_verified" if run_id else failure,
                    "scheduled_for": due, "generation": generation,
                    "first_seen_at": previous["first_seen_at"] if pending else now.isoformat(),
                    "last_seen_at": now.isoformat(), "last_notice_at": last_notice,
                    "notification_id": notice_id}
            if run_id:
                data["run_digest"] = cron.canonical_hash([key, run_id])
            db.add(NeuroEventLog(created_at=utc_now_naive(), domain=_DOMAIN, source=_SOURCE, event_type="cron.admission." + status,
                                 correlation_id=key, side_effect=status, payload=json.dumps(data)))
        return status
    except BOUNDARY_ERRORS:
        # Failure to persist never changes dispatch or acknowledges a notification.
        logger.warning("employee cron account audit unavailable job_id=%s", job.job_id)
        return "unknown"
