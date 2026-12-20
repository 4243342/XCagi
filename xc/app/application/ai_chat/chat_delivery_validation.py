"""Shape and encoding checks for saved chat identities before delivery."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from app.application.agent_orchestrator.run_models import AgentRun


def valid_chat_queue_metadata(run: AgentRun) -> bool:
    """Legacy fields may be absent. Never derive a turn key from broken text."""
    if not isinstance(run.user_id, str) or not isinstance(run.status, str):
        return False
    for field in ("runtime_context", "runtime_requests", "_xiaox_queued_request"):
        if run.metadata.get(field) is not None and not isinstance(run.metadata[field], dict):
            return False
    decision = run.metadata.get("approval_decision")
    if decision is not None and (
        not isinstance(decision, dict) or not isinstance(decision.get("decision"), str)
    ):
        return False
    context = run.metadata.get("runtime_context") or {}
    try:
        run.user_id.encode("utf-8")
        for field in ("turn_id", "session_id", "conversation_id", "mod_id"):
            value = context.get(field)
            if isinstance(value, str):
                value.encode("utf-8")
        for key, receipt in (run.metadata.get("runtime_requests") or {}).items():
            if not isinstance(key, str):
                return False
            key.encode("utf-8")
            if isinstance(receipt, dict) and isinstance(receipt.get("turn_id"), str):
                receipt["turn_id"].encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _delivery_scope(run: AgentRun) -> dict[str, Any] | None:
    context = run.metadata.get("runtime_context")
    if not isinstance(context, dict):
        context = {}
    session = str(context.get("session_id") or context.get("conversation_id") or "")
    revision = context.get("_conversation_revision")
    if (
        not run.user_id
        or not session
        or type(revision) is not int
        or context.get("session_id")
        and context.get("conversation_id")
        and str(context["session_id"]) != str(context["conversation_id"])
    ):
        return None
    return {
        "user_id": run.user_id,
        "tenant_id": str(context.get("tenant_id") or ""),
        "mod_id": str(context.get("mod_id") or context.get("active_mod_id") or ""),
        "session_id": session,
        "conversation_revision": revision,
    }
