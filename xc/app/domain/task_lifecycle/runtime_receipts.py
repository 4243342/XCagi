"""Receipt verification and run classification helpers for runtime results."""

from __future__ import annotations
import copy
import re
from typing import Any, Literal
from app.domain.task_lifecycle.agent_runtime_contract import (
    GOAL_PROTOCOL,
    canonical_digest,
    goal_answers,
    goal_evidence_snapshot,
    goal_report_coverage,
)
from app.domain.task_lifecycle.results import (
    execution_result_envelopes,
    execution_result_error,
    execution_result_outcome_unknown,
    execution_result_proven_not_executed,
    execution_result_states,
    verification_supports_business_completion,
    verified_document_navigation,
    navigation_read,
)
from app.domain.task_lifecycle.agent_runtime_result_base import (
    base_runtime_result as base_runtime_result,
)
from app.domain.task_lifecycle.agent_runtime_result_base import (
    interrupted_queue_result as interrupted_queue_result,
)
from app.domain.task_lifecycle.agent_runtime_result_base import (
    withhold_runtime_output as withhold_runtime_output,
)


def runtime_failure_diagnostics(run: Any, result: dict[str, Any]) -> dict[str, str]:
    """Describe the current failure; recovered attempts remain in their own ledger."""
    stage = kind = reason = ""
    if result.get("exit_status") in {"goal_verification_required", "goal_verification_invalid_gap"}:
        report = run.metadata.get("runtime_goal_verification") or {}
        stage = "goal_verification"
        kind = str(
            result["exit_status"]
            if result["exit_status"] == "goal_verification_invalid_gap"
            else report.get("error_code") or "goal_verification_required"
        )
        reason = str(report.get("feedback") or result.get("error") or "")
    elif result.get("execution_state") == "unknown":
        model_unknown = any(
            model_unsettled(run.metadata.get(key) or {})
            for key in ("xiaox_runtime", "codex_runtime")
        )
        stage = "model" if model_unknown else "business"
        kind = "model_usage_unknown" if model_unknown else "business_outcome_unknown"
        reason = str(result.get("error") or "")
    elif not result.get("ok") and result.get("execution_state") in {"failed", "blocked"}:
        stage = str(run.metadata.get("runtime_failure_stage") or "runtime")
        kind = str(
            run.metadata.get("runtime_failure_kind")
            or result.get("error_code")
            or result.get("exit_status")
            or "runtime_failed"
        )
        reason = str(run.metadata.get("runtime_failure_reason") or result.get("error") or "")
        if kind == "model_call_budget_exhausted":
            stage = "model"
        elif kind in {"tool_call_budget_exhausted", "tool_loop_detected"}:
            stage = "planning"
    return {"failure_stage": stage, "failure_kind": kind, "failure_reason": reason}


def receipt_state(row: dict[str, Any]) -> str:
    """Require the durable child state and its latest receipt to agree.

    A late success from a timed-out, cancelled or replaced attempt cannot
    overwrite the original unknown effect or license a second dispatch.
    """
    receipt = row.get("receipt")
    if not isinstance(receipt, dict) or not receipt:
        return "unknown"
    state = str(row.get("state") or "").strip()
    reported = str(receipt.get("status") or "").strip()
    if (
        not state
        or not reported
        or state != reported
        or state in {"claimed", "unknown", "interrupted", "partial", "timed_out"}
        or execution_result_outcome_unknown(receipt, include_execution=True)
    ):
        return "unknown"
    return state


def receipt_verified(row: dict[str, Any], *, peers=()) -> bool:
    """Only host-backed, settled receipts can be presented as verified operations."""
    receipt = row.get("receipt")
    if not isinstance(receipt, dict):
        return False
    try:
        fingerprint = canonical_digest(
            {key: row.get(key) for key in ("tool_id", "action", "params")}
        )
    except (TypeError, ValueError):
        return False
    return (
        row.get("state") == "completed"
        and bool(row.get("child_run_id"))
        and bool(row.get("child_task_id"))
        and row.get("fingerprint") == fingerprint
        and receipt.get("run_id") == row["child_run_id"]
        and receipt.get("task_id") == row["child_task_id"]
        and receipt_state(row) == "completed"
        and receipt.get("success") is True
        and (
            (receipt.get("verified") is True and verified_document_navigation(row))
            or (verification_supports_business_completion(receipt.get("verification"))
                and (receipt.get("verified") is True or (bool(peers) and navigation_read(row, peers, receipt_verified))))
        )
        and not execution_result_error(receipt)
    )


def receipt_read_complete(row: dict[str, Any], *, peers=()) -> bool:
    """Read-only receipts: independent verification or an accepted host contract check."""
    if receipt_verified(row, peers=peers):
        return True
    if row.get("tool_id") == "desktop_automation" or row.get("read_only") is not True:
        return False
    receipt = row.get("receipt")
    if not isinstance(receipt, dict):
        return False
    try:
        fingerprint = canonical_digest({key: row.get(key) for key in ("tool_id", "action", "params")})
    except (TypeError, ValueError):
        return False
    return (
        row.get("state") == "completed"
        and bool(row.get("child_run_id"))
        and bool(row.get("child_task_id"))
        and row.get("fingerprint") == fingerprint
        and receipt.get("run_id") == row["child_run_id"]
        and receipt.get("task_id") == row["child_task_id"]
        and receipt_state(row) == "completed"
        and receipt.get("success") is True
        and receipt.get("verified") is not True
        and verification_supports_business_completion(receipt.get("verification"))
        and not execution_result_error(receipt)
    )


def released_runtime_artifacts(result: dict[str, Any]) -> list[dict[str, Any]]:
    """Project only downloadable files proven by the original child readback."""
    if result.get("ok") is not True or result.get("execution_state") != "completed":
        return []
    return verified_receipt_artifacts(result.get("business_receipts") or [])


def verified_receipt_artifacts(
    rows: list[dict[str, Any]], *, drafts: bool = False
) -> list[dict[str, Any]]:
    """Extract individually proven artifacts without deciding the parent outcome."""
    from app.domain.office_draft import (
        DRAFT,
        content_digest,
        draft_action,
        draft_proposal,
    )

    files: dict[tuple[str, str], dict[str, Any]] = {}
    conflicts: set[tuple[str, str]] = set()
    protocol = "xcagi.result-verification.v1"
    for row in rows:
        if not isinstance(row, dict) or draft_action(row) != drafts or not receipt_verified(row):
            continue
        receipt, run_id = row["receipt"], row["child_run_id"]
        if not isinstance(run_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,160}", run_id):
            continue
        verification = receipt.get("verification") or {}
        if (
            not isinstance(verification, dict)
            or verification.get("accepted") is not True
            or verification.get("protocol", protocol) != protocol
        ):
            continue
        checked = {
            (evidence.get("artifact_id"), evidence.get("sha256"), evidence.get("draft_sha256"))
            for step in verification.get("steps") or []
            if isinstance(step, dict) and step.get("protocol", protocol) == protocol
            for check in step.get("checks") or []
            if isinstance(check, dict)
            and check.get("source") == "run_artifact"
            and check.get("status") == "passed"
            and isinstance(evidence := check.get("evidence"), dict)
            and evidence.get("run_id") == run_id
            and isinstance(evidence.get("artifact_id"), str)
            and isinstance(evidence.get("sha256"), str)
            and isinstance(evidence.get("draft_sha256", ""), str)
        }
        for artifact in receipt.get("artifacts") or []:
            if not isinstance(artifact, dict) or artifact.get("artifact_type") not in {
                "file",
                "office_document",
            }:
                continue
            artifact_id, name = artifact.get("artifact_id"), artifact.get("name")
            metadata = artifact.get("metadata") or {}
            digest = metadata.get("sha256") if isinstance(metadata, dict) else None
            if (
                not isinstance(artifact_id, str)
                or not re.fullmatch(r"[A-Za-z0-9_-]{1,160}", artifact_id)
                or not isinstance(name, str)
                or not name.strip()
                or not isinstance(digest, str)
                or not re.fullmatch(r"[0-9a-f]{64}", digest)
            ):
                continue
            marker = metadata.get(DRAFT)
            publication = {}
            if drafts:
                try:
                    proposal = draft_proposal(row["params"])
                except (TypeError, ValueError):
                    continue
                if (
                    not isinstance(marker, dict)
                    or marker
                    != {
                        **row["draft_scope"],
                        "previous_version": proposal["previous_version"],
                        "content_sha256": content_digest(proposal),
                    }
                    or type(marker.get("version")) is not int
                    or marker["version"] < 1
                ):
                    continue
                publication = {
                    "publication_status": "draft",
                    "version": marker["version"],
                    "previous_version": marker["previous_version"],
                }
            elif marker is not None:
                continue
            if (
                artifact_id,
                digest,
                canonical_digest(marker) if drafts else None,
            ) not in checked:
                continue
            uri = f"/api/agent/runs/{run_id}/artifacts/{artifact_id}"
            if artifact.get("uri") != uri:
                continue
            identity = (run_id, artifact_id)
            original = files.get(identity)
            if original is not None:
                if (
                    original["metadata"]["sha256"] != digest
                    or original["artifact_type"] != artifact["artifact_type"]
                ):
                    conflicts.add(identity)
                continue
            files[identity] = {
                "run_id": run_id,
                "artifact_id": artifact_id,
                "name": name,
                "uri": uri,
                "artifact_type": artifact["artifact_type"],
                "metadata": {"sha256": digest},
                **publication,
            }
    return [file for identity, file in files.items() if identity not in conflicts]


def receipt_settled_failure(row: dict[str, Any]) -> bool:
    """A failed child may release its parent only with a settled original effect."""
    receipt = row.get("receipt") or {}
    return (
        receipt_state(row) in {"failed", "not_started", "not_executed"}
        and receipt.get("success") is False
        and (row.get("read_only") is True or execution_result_proven_not_executed(receipt))
    )


def model_unsettled(metadata: dict[str, Any]) -> bool:
    return bool(metadata.get("model_reconciliation_required")) or any(
        isinstance(request, dict) and request.get("state") in {"reserved", "unknown"}
        for request in (metadata.get("model_requests") or {}).values()
    )


def classification_metadata(run: Any) -> dict[str, Any]:
    return {
        **copy.deepcopy(run.metadata["xiaox_runtime"]),
        "goal_contract": run.metadata.get("runtime_goal_contract"),
        "goal_verification": run.metadata.get("runtime_goal_verification"),
        "goal_answers": goal_answers(run),
        **(
            {"runtime_hierarchy": copy.deepcopy(run.metadata["runtime_hierarchy"])}
            if "runtime_hierarchy" in run.metadata
            else {}
        ),
    }


def hierarchy_review_state(metadata: dict[str, Any], rows: list[dict[str, Any]]) -> dict | None:
    """Derive optional tree proof from the same original call receipts, never model status."""
    if "runtime_hierarchy" not in metadata:
        return None
    from app.domain.task_lifecycle.hierarchy import hierarchy_snapshot

    try:
        return hierarchy_snapshot(
            metadata["runtime_hierarchy"], {str(row.get("call_id") or ""): row for row in rows}
        )
    except (KeyError, TypeError, ValueError):
        return {
            "hierarchy_digest": canonical_digest(metadata["runtime_hierarchy"]),
            "all_business_verified": False,
            "error_code": "hierarchy_invalid",
        }


def completion_receipt(metadata: dict, rows: list[dict], output: str) -> dict:
    """Bind a native result to its host receipts without claiming an independent review."""
    snapshot = goal_evidence_snapshot(metadata["goal_contract"], rows, output, metadata["goal_answers"])
    report = {
        "protocol": GOAL_PROTOCOL,
        "status": "not_required",
        "mode": "business" if rows else "reply",
        "goal_digest": snapshot["goal_digest"],
        "response_digest": snapshot["response_digest"],
        "evidence_digest": snapshot["digest"],
    }
    if hierarchy := hierarchy_review_state(metadata, rows):
        report["hierarchy_digest"] = hierarchy["hierarchy_digest"]
    return {**report, "report_digest": canonical_digest(report)}


def hierarchy_report_verified(
    metadata: dict[str, Any], rows: list[dict[str, Any]], report: dict[str, Any] | None
) -> bool:
    hierarchy = hierarchy_review_state(metadata, rows)
    return hierarchy is None or (
        hierarchy.get("all_business_verified") is True
        and (report or {}).get("hierarchy_digest") == hierarchy.get("hierarchy_digest")
    )

