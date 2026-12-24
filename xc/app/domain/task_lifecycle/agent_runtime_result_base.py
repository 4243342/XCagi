"""Base result envelope, output withholding, and interrupted queue projection helpers."""

from __future__ import annotations

import copy
from typing import Any

from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest


def base_runtime_result(run_id: str) -> dict[str, Any]:
    return {
        "handler": "agent",
        "runtime": "xiaox",
        "run_id": run_id,
        "ok": False,
        "business_completed": False,
        "verified_operations": False,
        "runtime_completed": False,
        "output": "",
        "rounds": 0,
        "tool_calls": [],
        "trajectory": [],
        "session_messages": [],
        "run_events": [],
        "retryable": False,
        "legacy_fallback_allowed": False,
    }


def withhold_runtime_output(
    result: dict[str, Any], *, status: str, error: str, preserve_artifacts: bool = False
) -> None:
    """Keep reviewed evidence, but retract an apparent success rejected by the host."""
    if isinstance(result.get("state_dimensions"), dict):
        result["state_dimensions"]["delivery_status"] = "withheld"
    result.pop("file_sources", None)
    if not preserve_artifacts:
        if files := result.pop("output_artifacts", None):
            result["artifacts"] = [item for item in result.get("artifacts", []) if item not in files]
        kept_output = "本轮结果未通过核验，未发布正文。"
    else:
        kept_output = result.get("output") or error
    result.update(
        ok=False,
        business_completed=False,
        reply_completed=False,
        exit_status=status,
        execution_state=status,
        error=error,
        output=kept_output,
        session_messages=[
            message for message in result.get("session_messages", []) if message["role"] == "user"
        ],
    )


def interrupted_queue_result(run: Any, request_key: str) -> dict[str, Any] | None:
    """Use the committed result only for the interrupted worker that owned this queue turn."""
    pending = run.metadata.get("_xiaox_queued_request") or {}
    binding = run.metadata.get("xiaox_runtime") or {}
    requests = run.metadata.get("runtime_requests") or {}
    generation = pending.get("generation")
    worker_turn = pending.get("worker_turn_id")
    if (
        run.status != "blocked"
        or pending.get("request_key") != request_key
        or pending.get("state") != "queued"
        or (requests.get(request_key) or {}).get("state") != "queued"
        or type(generation) is not int
        or binding.get("generation") != generation + 1
        or binding.get("coordinator_active") is not False
        or binding.get("revoked") is not True
        or not isinstance(worker_turn, str)
        or not worker_turn
    ):
        return None
    worker_key = canonical_digest({"turn_id": worker_turn, "owner": run.user_id})
    worker = requests.get(worker_key) or {}
    result = run.final_output.get("xiaox_result")
    if (
        worker.get("state") == "interrupted"
        and worker.get("turn_id") == worker_turn
        and isinstance(result, dict)
        and result.get("run_id") == run.run_id
        and result.get("execution_state") == "unknown"
        and result.get("reconciliation_required") is True
        and result.get("ok") is False
    ):
        return copy.deepcopy(result)
    return None
