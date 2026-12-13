"""Policy for owner-enrolled notices about an original confirmed execution failure."""

from __future__ import annotations

from typing import Any
from uuid import uuid4

from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
from app.domain.task_lifecycle.results import execution_result_outcome_unknown


def registration_notice_grant(*, enabled, same_enrollment, previous, requested):
    """A new enrollment or a revoked preference cannot notify about an older slot."""
    if not enabled or requested is False:
        return None
    if same_enrollment and isinstance(previous, str) and previous:
        return previous
    return uuid4().hex if requested is True else None


def failure_receipt_key(*, queue, run, result_state, open_effects, recipient_scope):
    """Return one stable key for the confirmed failure of this attempted execution."""
    if (
        run.status != "failed"
        or result_state != "failed"
        or queue.state != "failed"
        or type(queue.execution_count) is not int
        or queue.execution_count <= 0
        or not queue.finished_at
        or queue.lease_owner
        or queue.lease_expires_at
        or open_effects
        or execution_result_outcome_unknown(run.final_output, include_execution=True)
    ):
        return None
    return canonical_digest(
        [
            "employee_cron.execution_failed",
            queue.task_id,
            run.run_id,
            queue.execution_count,
            recipient_scope,
            run.user_id,
        ]
    )


def result_receipt_key(
    *,
    queue: Any,
    run: Any,
    result_state: str,
    verification_state: str,
    open_effects: Any,
    recipient_scope: str,
) -> str | None:
    """A settled independently verified result can notify, never imply acceptance."""
    if (
        run.status != "completed"
        or result_state != "completed"
        or verification_state != "passed"
        or queue.state not in {"completed", "succeeded"}
        or type(queue.execution_count) is not int
        or queue.execution_count <= 0
        or not queue.finished_at
        or queue.lease_owner
        or queue.lease_expires_at
        or open_effects
        or execution_result_outcome_unknown(run.final_output, include_execution=True)
    ):
        return None
    return canonical_digest(
        [
            "employee_cron.result_ready",
            queue.task_id,
            run.run_id,
            queue.execution_count,
            recipient_scope,
            run.user_id,
        ]
    )
