"""Read-only admission predicate for original Xiaox receipt projection."""

from __future__ import annotations

from typing import Any

from app.application.agent_orchestrator.run_models import AgentRun
from app.domain.task_lifecycle.agent_runtime_results import (
    ACTIVE_STATES,
    WAITING_STATES,
    model_unsettled,
    receipt_settled_failure,
    receipt_state,
    receipt_verified,
    verified_receipt_artifacts,
)
from app.domain.task_lifecycle.verification_schedule import readable_review_source


def projection_allowed(run: AgentRun) -> bool:
    metadata = run.metadata.get("xiaox_runtime") or {}
    queued = run.metadata.get("_xiaox_queued_request") or {}
    return bool(
        run.metadata.get("runtime_type") == "xiaox"
        and run.status in {"waiting_user", "running", "blocked", "unknown"}
        and run.metadata.get("runtime_goal_contract")
        and readable_review_source(run)
        and metadata.get("calls")
        and not metadata.get("coordinator_active")
        and metadata.get("revoked") is True
        and metadata.get("close_reason") not in {"cancelled", "paused"}
        and not model_unsettled(metadata)
        and queued.get("state") != "queued"
    )


def _settled_continuation_evidence(row: dict[str, Any]) -> bool:
    """A finished contract-checked read is settled evidence, not a verified write."""
    if receipt_verified(row) or receipt_settled_failure(row):
        return True
    from app.domain.task_lifecycle.results import (
        execution_result_outcome_unknown,
        verification_supports_business_completion,
    )

    receipt = row.get("receipt") or {}
    if row.get("read_only") is not True or receipt.get("reconciliation_required") is True:
        return False
    if execution_result_outcome_unknown(receipt, include_execution=True):
        return False
    state = receipt_state(row)
    if state in {"cancelled", "rejected"}:
        return receipt.get("success") is False
    return (
        state == "completed"
        and receipt.get("success") is True
        and verification_supports_business_completion(receipt.get("verification"))
    )


def _continuation_ready(run: AgentRun, rows: list[dict[str, Any]]) -> bool:
    """Resume once on new settled child evidence; never replay the child itself."""
    if not rows or not all(_settled_continuation_evidence(row) for row in rows):
        return False
    previous = run.final_output.get("xiaox_result") or {}
    if previous.get("exit_status") == "continuation_pending":
        return True
    prior = {str(row.get("call_id")): row for row in previous.get("business_receipts") or []}
    return any(
        receipt_state(prior[str(row["call_id"])]) in WAITING_STATES | ACTIVE_STATES
        for row in rows
        if str(row.get("call_id")) in prior
    )


def verified_draft_review_ready(
    run: AgentRun, rows: list[dict[str, Any]], result: dict[str, Any], status: str
) -> bool:
    metadata = run.metadata["xiaox_runtime"]
    # The native turn ends at approval. Only its verified draft can now await review.
    source_key = run.metadata.get("runtime_current_request_key")
    request = (run.metadata.get("runtime_requests") or {}).get(source_key) or {}
    original = request.get("result") or {}
    return bool(
        status == "failed"
        and metadata.get("runtime_status") == "failed"
        and source_key
        and request.get("state") == "returned"
        and original.get("pending_approval") is True
        and original.get("execution_state") == "waiting_user"
        and original.get("run_id") == run.run_id
        and all(receipt_verified(row) for row in rows)
        and not result.get("reconciliation_required")
        and verified_receipt_artifacts(
            [row for row in rows if (row.get("draft_scope") or {}).get("request_key") == source_key],
            drafts=True,
        )
    )
