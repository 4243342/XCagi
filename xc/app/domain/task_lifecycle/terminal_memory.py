"""Bind a terminal memory delivery to the original task, scope and verified calls."""

from typing import Any

from app.utils.path_io.json_records import canonical_digest as canonical_hash


def delivery_identity(run: Any, report: dict[str, Any], summary: str) -> dict[str, Any]:
    task = run.metadata["task_context"]
    ctx = run.metadata.get("runtime_context") or {}
    evidence = canonical_hash(
        [
            {
                key: row.get(key)
                for key in (
                    "call_id",
                    "status",
                    "contract_sha256",
                    "output_sha256",
                    "evidence_sha256",
                )
            }
            for row in report["steps"]
        ]
    )
    feedback_id = canonical_hash([run.run_id, run.status, summary, evidence])
    return {
        "run_id": run.run_id,
        "task_id": str(task["task_id"]),
        "root_run_id": str(task["root_run_id"]),
        "turn_id": str(task.get("turn_id") or ctx.get("turn_id") or ""),
        "tenant_id": str(ctx.get("tenant_id") or ""),
        "intent": run.intent,
        "status": str(run.status),
        "verification_status": report["status"],
        "evidence_sha256": evidence,
        "feedback_id": feedback_id,
        "delivery_scope_sha256": canonical_hash(
            [
                run.user_id,
                ctx.get("_actor_authorization"),
                ctx.get("_mod_authorization"),
                ctx.get("session_id"),
                ctx.get("conversation_id"),
                ctx.get("_conversation_revision"),
            ]
        ),
    }


def intent_digest(run: Any, identity: dict[str, Any]) -> str:
    """Additional bindings for first delivery, without changing legacy idempotency keys."""
    ctx = run.metadata.get("runtime_context") or {}
    return canonical_hash(
        [
            identity,
            run.message,
            run.metadata.get("plan_revision"),
            ctx.get("user_id"),
            ctx.get("mod_id"),
            ctx.get("active_mod_id"),
            ctx.get("memory_capture_enabled"),
            [[c.step_id, c.call_id, c.tool_id, c.action, c.status] for c in run.tool_calls],
        ]
    )
