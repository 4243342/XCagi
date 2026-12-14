"""Read-only admission predicate for original Xiaox receipt projection."""

from __future__ import annotations

from app.application.agent_orchestrator.run_models import AgentRun
from app.domain.task_lifecycle.agent_runtime_results import model_unsettled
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
