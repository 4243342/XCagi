"""Optional durable input deadlines for original, unexecuted read-only work."""

from __future__ import annotations

import os
from copy import deepcopy

from sqlalchemy import inspect, select
from sqlalchemy.exc import OperationalError

from app.application.agent_orchestrator.run_models import AgentRun
from app.application.agent_orchestrator.task_execution_models import _deadline, same_execution_run
from app.application.agent_orchestrator.task_models import tenant_id_of_run
from app.domain.task_lifecycle.clarification_deadline import (
    clarification_event_step_id,
    input_deadline_elapsed,
    input_wait_binding,
    pending_question,
    unexecuted_target,
)
from app.utils.operational_errors import is_database_transaction_conflict
from app.utils.time import utc_now_iso


def publish_deadline(db, run: AgentRun, previous: AgentRun | None) -> None:
    """Called under the run row lock. Old waits never acquire a retroactive deadline."""
    question = pending_question(run)
    if not question:
        return
    parts = unexecuted_target(run, question.get("step_id"))
    if not parts:
        return
    step, target = parts
    question.pop("input_deadline", None)
    step.output.pop("input_deadline", None)
    prior_step = (
        next((s for s in previous.steps if s.step_id == step.step_id), None) if previous else None
    )
    if (
        previous is not None
        and prior_step
        and any(
            e.event_type == "step.clarification_required"
            and clarification_event_step_id(e) == step.step_id
            for e in previous.events
        )
    ):
        # Re-rendering the original question (including after pause) cannot
        # renew an existing deadline or impose a new one on a historical wait.
        receipt = prior_step.output.get("input_deadline")
    else:
        if os.environ.get("XCAGI_NATIVE_READ_CLARIFICATION_DEADLINES") != "1":
            return
        from app.application.agent_orchestrator.tool_spec import get_tool_action_spec
        from app.application.workflow.clarification_lifecycle import clarification_ttl_seconds

        if target.tool_id.startswith("mcp__"):
            return
        spec = get_tool_action_spec(target.tool_id, target.action)
        detail = step.params.get("clarification") or {}
        if (
            not spec
            or not spec.read_only
            or detail.get("reason") != "missing_required"
            or not question.get("fields")
            or not run.user_id
            or not tenant_id_of_run(run)
            or run.metadata.get("runtime_type") == "xiaox"
        ):
            return
        event = next(
            (
                e
                for e in reversed(run.events)
                if e.run_id == run.run_id
                and e.event_type == "step.clarification_required"
                and clarification_event_step_id(e) == step.step_id
            ),
            None,
        )
        if event is None:
            return
        schema = inspect(db.connection())
        if not all(
            schema.has_table(table) for table in ("agent_task_executions", "task_lifecycle_records")
        ):
            raise ValueError("持久补答期限需要先部署原任务队列与生命周期账本")
        at = _deadline(event.created_at, clarification_ttl_seconds())
        receipt = {
            "at": at,
            "wait_event": event.event_id,
            "binding": input_wait_binding(
                run, step, target, event.event_id, at, tenant_id_of_run(run)
            ),
        }
    if receipt:
        question["input_deadline"] = deepcopy(receipt)
        step.output["input_deadline"] = deepcopy(receipt)


def guard_answer(db, previous, candidate, *, now):
    """Called after acquiring the original run fence, including external and sync answers."""
    from app.application.agent_orchestrator.clarification import ClarificationAnswerError
    from app.application.agent_orchestrator.tool_permission import actor_tool_denial

    question = pending_question(previous)
    if "input_deadline" not in question or candidate.status not in {"queued", "running"}:
        return False
    if input_deadline_elapsed(previous, now, tenant_id_of_run(previous)) is not False:
        raise ClarificationAnswerError("原补答期限已过或凭据已变化，请重新核对任务")
    from app.db.models.agent import AgentTaskExecutionRecord
    from app.db.models.task_lifecycle import TaskLifecycleRecord
    from app.domain.task_lifecycle.control import SessionBook, TaskLifecycleError

    queue = db.get(AgentTaskExecutionRecord, previous.run_id)
    if queue and (
        not same_execution_run(previous, queue) or queue.lease_owner or queue.lease_expires_at
    ):
        raise ClarificationAnswerError("原队列或未决效果需要独立核验")
    key = ("agent", tenant_id_of_run(previous), previous.run_id)
    row = db.get(TaskLifecycleRecord, key, with_for_update=True)
    try:
        body = SessionBook.decode_body(row.body_json if row is not None else None, strict=True)
    except TaskLifecycleError as exc:
        raise ClarificationAnswerError("原任务执行回执异常，请先核对原始记录") from exc
    if body.get("effects"):
        raise ClarificationAnswerError("原队列或未决效果需要独立核验")
    if queue and queue.state != "waiting_input":
        from app.application.agent_orchestrator.task_execution_models import resumed_execution_state

        history = body.get("history") or []
        last = history[-1] if history and isinstance(history[-1], dict) else {}
        latest = next(
            (e for e in reversed(previous.events) if e.event_type != "run.state_changed"), None
        )
        # Older SQL resumes left the last lifecycle entry parked at pause.
        # Give the owner a recovery path without changing any approval or queue row.
        if (
            queue.state == "waiting_approval"
            and last.get("from") == "waiting_input"
            and last.get("to") == "paused"
            and latest is not None
            and latest.event_type == "run.resumed"
            and latest.run_id == previous.run_id
            and resumed_execution_state(previous) == "waiting_input"
        ):
            raise ClarificationAnswerError(
                "原任务恢复后仍未回到补答队列，请暂停并恢复原任务，再于原期限内补答。"
            )
        raise ClarificationAnswerError("原队列或未决效果需要独立核验")
    step, original = unexecuted_target(previous, question["step_id"])
    target = next((s for s in candidate.steps if s.step_id == original.step_id), None)
    if (
        candidate.user_id != previous.user_id
        or tenant_id_of_run(candidate) != tenant_id_of_run(previous)
        or target is None
        or (target.node_id, target.tool_id, target.action)
        != (original.node_id, original.tool_id, original.action)
        or not any(
            e.event_type == "step.clarification_answered"
            and e.data.get("step_id") == step.step_id
            and e.data.get("answered_by") == previous.user_id
            for e in candidate.events[len(previous.events) :]
        )
        or actor_tool_denial(
            original.tool_id,
            original.action,
            previous.metadata.get("runtime_context") or {},
            target.params,
        )
    ):
        raise ClarificationAnswerError("原补答身份、目标或授权已变化")
    return True


def _fence_expiry(db, run_id):
    from app.application.agent_orchestrator.task_execution_sql_repository import (
        fence_unleased_observation,
    )

    connection = db.connection()
    if connection.dialect.name == "postgresql":
        # Cover the queue, parent and receipt locks for this transaction only.
        timeout = int(
            connection.exec_driver_sql(
                "SELECT setting FROM pg_settings WHERE name = 'lock_timeout'"
            ).scalar_one()
        )
        if timeout == 0 or timeout > 50:
            connection.exec_driver_sql("SET LOCAL lock_timeout = '50ms'")
    elif connection.dialect.name == "sqlite":
        # The queue fence acquires the SQLite writer. Restore the pooled setting.
        timeout = connection.exec_driver_sql("PRAGMA busy_timeout").scalar_one()
        if timeout > 50:
            connection.exec_driver_sql("PRAGMA busy_timeout=50")
            try:
                return fence_unleased_observation(db, run_id)
            finally:
                connection.exec_driver_sql(f"PRAGMA busy_timeout={timeout}")
    return fence_unleased_observation(db, run_id)


def _expire(repository, run_id):
    from app.db.models.agent import AgentRunRecord, AgentTaskExecutionRecord
    from app.db.models.task_lifecycle import TaskLifecycleRecord
    from app.domain.task_lifecycle.control import SessionBook, TaskLifecycleError, remember

    with repository.transaction() as db:
        if not _fence_expiry(db, run_id):
            return False
        record = db.get(AgentRunRecord, run_id, with_for_update=True)
        run = repository._record_to_run(record) if record is not None else None
        if run is None or record.user_id != run.user_id or record.status != run.status:
            return False
        queue = db.get(AgentTaskExecutionRecord, run_id)
        if queue and (
            not same_execution_run(run, queue) or queue.state not in {"waiting_input", "unknown"}
        ):
            return False
        now = utc_now_iso()
        if input_deadline_elapsed(run, now, tenant_id_of_run(run)) is not True:
            return False
        book = SessionBook(db)
        tenant = tenant_id_of_run(run)
        row = db.get(TaskLifecycleRecord, ("agent", tenant, run_id), with_for_update=True)
        try:
            history = book.decode_body(row.body_json if row is not None else None, strict=True)
        except TaskLifecycleError:
            return False
        if not isinstance(history.get("effects", []), list):
            return False
        # This decision is exclusively about the missing answer. All original
        # calls, independent results and unsettled effect IDs stay intact.
        updated = deepcopy(run)
        field = pending_question(updated)
        step, _ = unexecuted_target(updated, field["step_id"])
        updated.status = "blocked"
        step.status = "skipped"
        step.finished_at = now
        step.error = updated.error = "补答已到期，请原负责人重新核对任务"
        field["input_status"] = step.output["input_status"] = "input_expired"
        field["expired_at"] = step.output["expired_at"] = now
        updated.final_output["error_code"] = "input_expired"
        verification_required = bool(history.get("effects") or (queue and queue.state == "unknown"))
        if verification_required:
            updated.final_output["requires_effect_verification"] = True
        updated.add_event(
            "step.clarification_expired",
            updated.error,
            {
                "step_id": step.step_id,
                "target_node_id": step.params["target_node_id"],
                "input_deadline": field["input_deadline"],
                "expired_at": now,
                "requires_effect_verification": verification_required,
            },
        )
        if not repository.save_if_unchanged_in_session(db, updated, run, require_uncontrolled=True):
            return False
        if queue and queue.state == "waiting_input":
            queue.state = "unknown" if history.get("effects") else "blocked"
            queue.last_error_code = (
                "needs_verification" if history.get("effects") else "input_expired"
            )
            queue.updated_at = now
            remember(
                history,
                at=now,
                source="waiting_input",
                target=queue.state,
                code=queue.last_error_code,
                actor="",
            )
            book.put("agent", tenant, run_id, history)
        return True


def reconcile_input_deadlines(*, repository, stopped, cursor):
    from app.db.models.agent import AgentRunRecord

    if stopped():
        return 0
    with repository.transaction(read_only=True) as db:
        rows = list(
            db.scalars(
                select(AgentRunRecord.run_id)
                .where(
                    AgentRunRecord.status == "waiting_user",
                    AgentRunRecord.run_id > cursor.get("after", ""),
                )
                .order_by(AgentRunRecord.run_id)
                .limit(8)
            )
        )
    if not rows:
        cursor.clear()
    count = 0
    for run_id in rows:
        if stopped():
            break
        # Skip unconfigured and historical waits before obtaining a write lock.
        run = repository.get(run_id)
        if (
            run is not None
            and input_deadline_elapsed(run, utc_now_iso(), tenant_id_of_run(run)) is True
        ):
            try:
                count += _expire(repository, run_id)
            except OperationalError as error:
                # Revisit the rolled-back wait after the cursor wraps.
                if not is_database_transaction_conflict(error):
                    raise
        cursor["after"] = run_id
    return count
