"""Validate saved goal review schedules, receipts and source records before recovery."""

import sys
from typing import Any


def valid_recovery_time(value: Any) -> bool:
    # math.isfinite converts integers to float and can overflow on stored JSON.
    return type(value) in (int, float) and 0 <= value <= sys.float_info.max


def readable_review_progress(job: Any) -> bool:
    """Check stored containers before counting batches or reading a settled response."""
    if not isinstance(job, dict) or not isinstance(job.get("progress", {}), dict):
        return False
    checkpoint = job.get("batch_checkpoint")
    if checkpoint is None:
        return True
    if not isinstance(checkpoint, dict):
        return False
    reports = checkpoint.get("reports")
    count = checkpoint.get("batch_count")
    return (
        type(count) is int
        and count > 0
        and isinstance(reports, list)
        and len(reports) <= count
        and all(
            isinstance(row, dict)
            and row.get("batch_id") == f"batch-{index}"
            and isinstance(row.get("report"), dict)
            and row["report"].get("status") in ("verified", "needs_work")
            for index, row in enumerate(reports)
        )
    )


def valid_schedule(job: Any) -> bool:
    if not readable_review_progress(job) or not isinstance(job.get("state"), str):
        return False
    attempts = job.get("attempts")
    due = job.get("next_attempt_at")
    return type(attempts) is int and 1 <= attempts <= 3 and valid_recovery_time(due)


def readable_review_inputs(metadata: dict[str, Any]) -> bool:
    """Validate saved request containers before rebuilding the original goal."""
    for key in ("runtime_context", "_xiaox_input_data"):
        value = metadata.get(key)
        if value is not None and not isinstance(value, dict):
            return False
    requests = metadata.get("runtime_requests", {})
    if not isinstance(requests, dict) or not all(
        isinstance(row, dict) for row in requests.values()
    ):
        return False
    if not isinstance(metadata.get("_xiaox_queued_request", {}), dict):
        return False
    history = metadata.get("_xiaox_history")
    return history is None or (
        isinstance(history, list)
        and all(isinstance(row, dict) and isinstance(row.get("role"), str) for row in history)
    )


def readable_review_budget(metadata: dict[str, Any]) -> bool:
    """Validate the saved clock and reserve before reading the original review."""
    config = metadata.get("runtime_config", {})
    reserve = metadata.get("verification_budget", {})
    if not isinstance(config, dict) or not isinstance(reserve, dict):
        return False
    if not valid_recovery_time(config.get("max_active_seconds", 0)) or not valid_recovery_time(
        reserve.get("seconds", 0)
    ):
        return False
    for key in ("active_started_at", "deadline_at", "active_seconds", "active_reserved_seconds"):
        if metadata.get(key) is not None and not valid_recovery_time(metadata[key]):
            return False
    active = metadata.get("active_budget")
    if active is not None and (
        not isinstance(active, dict)
        or not isinstance(active.get("measured"), list)
        or not isinstance(active.get("unconfirmed"), dict)
        or not isinstance(active.get("legacy_unresolved", {}), dict)
        or not all(
            valid_recovery_time(active.get(key))
            for key in ("initial_seconds", "limit", "verification_seconds")
        )
    ):
        return False
    return True


def readable_review_receipts(metadata: Any) -> bool:
    """Never treat a damaged call map as an empty history on recovery."""
    if not isinstance(metadata, dict):
        return False
    if not isinstance(metadata.get("close_reason", ""), str):
        return False
    if not readable_review_budget(metadata):
        return False
    calls = metadata.get("calls", {})
    requests = metadata.get("model_requests", {})
    if not isinstance(calls, dict) or not isinstance(requests, dict):
        return False
    for key, call in calls.items():
        if not key or not isinstance(call, dict):
            return False
        child = call.get("child_task_id")
        if not isinstance(child, str) or not child.strip():
            return False
        if not isinstance(call.get("created_at", ""), str):
            return False
    return all(
        key and isinstance(row, dict) and row.get("state") in ("completed", "failed", "cancelled")
        for key, row in requests.items()
    )


def readable_review_source(run: Any) -> bool:
    """Check the original request index and result before refreshing any receipts."""
    if not readable_review_inputs(run.metadata):
        return False
    if not isinstance(run.final_output, dict):
        return False
    result = run.final_output.get("xiaox_result", {})
    if not isinstance(result, dict):
        return False
    receipts = result.get("business_receipts", [])
    if not isinstance(receipts, list) or not all(isinstance(row, dict) for row in receipts):
        return False
    if "pending_model_checkpoint" in result:
        checkpoint = result["pending_model_checkpoint"]
        if not isinstance(checkpoint, str) or not checkpoint.strip():
            return False
    return readable_review_receipts(run.metadata.get("xiaox_runtime"))


def malformed_goal_checkpoint(metadata: Any, *keys: str) -> bool:
    if not isinstance(metadata, dict):
        return True
    for key in keys:
        value = metadata.get(key)
        if value is not None and (
            not isinstance(value, dict)
            or (value and not isinstance(value.get("state"), str))
            or not valid_recovery_time(value.get("observed_at", 0))
            or not valid_recovery_time(value.get("started_at", 0))
        ):
            return True
    if any(metadata.get(key) for key in keys):
        # Neither the direct review nor generic restart pass can infer an
        # expired owner from a damaged lease or an unreadable request index.
        runtime = metadata.get("xiaox_runtime", {})
        return (
            not isinstance(runtime, dict)
            or not valid_recovery_time(runtime.get("expires_at", 0))
            or not readable_review_budget(runtime)
            or not readable_review_inputs(metadata)
        )
    return False
