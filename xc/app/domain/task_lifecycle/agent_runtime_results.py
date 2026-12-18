"""Pure completion decisions from durable business and model-usage receipts."""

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

READ_FAILURE_MESSAGE = "业务数据读取未完成，统计结果不完整。请重新查询。"
INCOMPLETE_GOAL_MESSAGE = (
    "本轮未通过完整性核验，原任务与回执已保留，请核对后重试。整体目标尚未核验完成。"
)
ClassifiedRunStatus = Literal["blocked", "waiting_user", "running", "failed", "completed"]
WAITING_STATES = frozenset({"waiting_user", "waiting_approval", "pending_approval", "waiting_auth"})
ACTIVE_STATES = frozenset({"queued", "planning", "running", "retrying", "submitted", "accepted"})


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


def withhold_runtime_output(result: dict[str, Any], *, status: str, error: str) -> None:
    """Keep reviewed evidence, but retract an apparent success rejected by the host."""
    if isinstance(result.get("state_dimensions"), dict):
        result["state_dimensions"]["delivery_status"] = "withheld"
    result.pop("file_sources", None)
    if files := result.pop("output_artifacts", None):
        result["artifacts"] = [item for item in result.get("artifacts", []) if item not in files]
    result.update(
        ok=False,
        business_completed=False,
        reply_completed=False,
        exit_status=status,
        execution_state=status,
        error=error,
        output="本轮结果未通过核验，未发布正文。",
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


def failure_diagnostics(run: Any, result: dict[str, Any]) -> dict[str, str]:
    """Preserve the legacy import while using the authoritative runtime classifier."""
    return runtime_failure_diagnostics(run, result)


def read_failure_message(rows: list[dict[str, Any]]) -> str:
    """Show only allowlisted counts from verified, single-operation overview reads."""
    facts: dict[str, set[int]] = {}

    def count(label: str, value: Any) -> None:
        if type(value) is int and value >= 0:
            facts.setdefault(label, set()).add(value)

    for row in rows:
        tool = row.get("tool_id")
        if (
            tool not in ("market", "delivery")
            or row.get("action") != "overview"
            or row.get("read_only") is not True
            or not receipt_verified(row)
        ):
            continue
        calls = row["receipt"].get("tool_calls")
        if not isinstance(calls, list) or len(calls) != 1 or not isinstance(calls[0], dict):
            continue
        call = calls[0]
        if call.get("tool_id") != tool or call.get("action") != "overview":
            continue
        output = call.get("output")
        if not isinstance(output, dict) or output.get("success") is not True:
            continue
        data = output.get("data")
        if not isinstance(data, dict):
            continue
        if tool == "market":
            counts = data.get("counts")
            if data.get("source") == "market_admin_catalog" and isinstance(counts, dict):
                count("市场商品", counts.get("total"))
                count("在架", counts.get("listed"))
        else:
            standard = data.get("standard")
            if (
                isinstance(standard, dict)
                and standard.get("source") == "standard_delivery_accounts"
            ):
                summary = standard.get("summary")
                if isinstance(summary, dict):
                    count("买断交付", summary.get("purchased_accounts"))
                    count("完成", summary.get("completed"))
                    count("待安装", summary.get("pending_install"))
            count("企业客户", data.get("enterprise_customers"))
    values = [f"{label} {next(iter(nums))}" for label, nums in facts.items() if len(nums) == 1]
    dispatch_reasons = {
        "permission": "查询派发时权限不足，请核对当前账号的查询权限。",
        "transient": "查询派发时服务暂时不可用，请稍后再查。",
        "permanent": "查询派发失败，请管理员检查服务配置。",
        "programming": "查询派发时发生程序错误，请联系管理员。",
    }
    for row in reversed(rows):
        receipt = row.get("receipt") or {}
        if (
            row.get("read_only") is True
            and row.get("state") == receipt.get("status") == "failed"
            and receipt.get("error_code") == "worker_execution_failed"
            and receipt.get("failure_stage") == "dispatch"
            and receipt.get("success") is False
            and receipt.get("tool_calls") == []
            and row.get("child_run_id")
            and row["child_run_id"] == receipt.get("run_id")
            and row.get("child_task_id")
            and row["child_task_id"] == receipt.get("task_id")
            and not _read_receipt_conflicts(row, receipt)
            and isinstance(kind := receipt.get("failure_kind"), str)
            and kind in dispatch_reasons
        ):
            prefix = "已取得的统计：" + "，".join(values) + "。" if values else ""
            return prefix + "有一项查询未启动。" + dispatch_reasons[kind]
    for row in reversed(rows):
        receipt = row.get("receipt") or {}
        message = str(receipt.get("message") or "").strip()
        if (
            row.get("read_only") is True
            and row.get("state") in _READ_FAILURE_STATES
            and row.get("state") == receipt.get("status")
            and message
            and message != READ_FAILURE_MESSAGE
        ):
            prefix = "已取得的统计：" + "，".join(values) + "。" if values else ""
            if row.get("state") in {"cancelled", "rejected"}:
                message = "操作已取消，未执行。"
            return prefix + message
    return (
        "已取得的统计：" + "，".join(values) + "。其余数据未能读取，请重新查询缺失项。"
        if values
        else READ_FAILURE_MESSAGE
    )


_READ_FAILURE_STATES = (
    "failed",
    "timed_out",
    "interrupted",
    "unknown",
    "not_started",
    "not_executed",
    "cancelled",
    "rejected",
)


def _read_receipt_conflicts(row: dict[str, Any], receipt: dict[str, Any]) -> bool:
    # Older failed reads can lack identifiers. Never ignore an explicit mismatch.
    for key in ("run_id", "task_id"):
        if receipt.get(key) and receipt[key] != row.get("child_" + key):
            return True
    for part in execution_result_envelopes(receipt, include_execution=True):
        if (
            part.get("pending_approval")
            or part.get("committed")
            or part.get("verified")
            or part.get("reconciliation_required")
            or part.get("requires_reconciliation")
            or part.get("success") is True
            or part.get("ok") is True
            or not execution_result_states(part).issubset(_READ_FAILURE_STATES)
        ):
            return True
    return False


def terminal_read_failure(rows: list[dict[str, Any]]) -> bool:
    """Every business call must be a verified read or a matching failed read."""
    failed = False
    for row in rows:
        if not isinstance(row, dict) or row.get("read_only") is not True:
            return False
        if receipt_verified(row):
            continue
        receipt = row.get("receipt")
        if (
            not isinstance(receipt, dict)
            or row.get("state") not in _READ_FAILURE_STATES
            or receipt.get("status") != row["state"]
            or receipt.get("success") is not False
            or _read_receipt_conflicts(row, receipt)
            or receipt.get("needs_user_input")
            or receipt.get("run_id") != row.get("child_run_id")
            or receipt.get("task_id") != row.get("child_task_id")
        ):
            return False
        # Only the matching outer read status is eligible for this exception.
        # A child reconciliation flag, nested uncertainty or accepted verification
        # contradicts a definitive failure and must retain the original receipt.
        report = receipt.get("verification")
        if report is not None and (
            not isinstance(report, dict)
            or report.get("accepted")
            or verification_supports_business_completion(report)
        ):
            return False
        if execution_result_outcome_unknown(
            {key: value for key, value in receipt.items() if key != "status"},
            include_execution=True,
        ):
            return False
        failed = True
    return failed


def classify_runtime_result(
    result: dict[str, Any],
    rows: list[dict[str, Any]],
    metadata: dict[str, Any],
    completion_mode: str,
    runtime_status: str,
) -> ClassifiedRunStatus:
    """Return the parent state using durable receipts, not model wording."""
    result.update(
        ok=False, business_completed=False, verified_operations=False, reply_completed=False
    )
    if result.get("error_code") == "tool_evidence_missing":
        message = "未能调用平台工具核实业务数据，本轮不提供推测结果。请重试。"
        result.update(
            runtime_status=runtime_status,
            runtime_completed=runtime_status == "completed",
            exit_status="failed",
            execution_state="failed",
            error=str(
                result.get("error")
                or "任务要求查询或操作平台业务数据，但未调用任何平台工具，未取得执行回执，结果未发布。"
            ),
            output=message,
            goal_response="",
            session_messages=[
                item for item in result.get("session_messages", []) if item.get("role") == "user"
            ],
        )
        return "failed"
    result["business_receipts"] = copy.deepcopy(rows)
    result["tool_calls"] = [
        {
            "tool": f"{row.get('tool_id', '')}.{row.get('action', '')}",
            "action_id": row.get("call_id"),
            "args": row.get("params") or {},
            "run_id": row.get("child_run_id"),
            "task_id": row.get("child_task_id"),
            "success": receipt_state(row) == "completed"
            and (row.get("receipt") or {}).get("success") is True,
            "verified": receipt_verified(row, peers=rows),
            "execution_state": receipt_state(row),
        }
        for row in rows
    ]
    states = {receipt_state(row) for row in rows}
    # A successful write claim without host identity/verification may have
    # committed. Do not promote it to a confirmed effect or allow a replay.
    unbound_write = any(
        receipt_state(row) == "completed"
        and row.get("read_only") is not True
        and row["receipt"].get("success") is True
        and not receipt_verified(row)
        for row in rows
    )
    # Only terminal host-classified reads can fail without a write to reconcile.
    # Missing, conflicting or active receipts and unsettled model usage stay fenced.
    if (
        runtime_status in {"failed", "completed"}
        and (not result.get("error_code") or result["error_code"] == "business_read_failed")
        and ("unknown" in states or (runtime_status == "failed" and "failed" in states))
        and not model_unsettled(metadata)
        and not execution_result_outcome_unknown(result, include_execution=True)
        and not result.get("pending_approval")
        and terminal_read_failure(rows)
    ):
        result.update(
            exit_status="failed",
            execution_state="failed",
            error_code="business_read_failed",
            error=READ_FAILURE_MESSAGE,
            output=read_failure_message(rows),
            reconciliation_required=False,
        )
        return "failed"
    if "unknown" in states or unbound_write or model_unsettled(metadata):
        notice = "执行或模型计量结果尚未确定，请核对原任务回执"
        lines = [notice + "。"]
        verified_reads = [
            row for row in rows if row.get("read_only") is True and receipt_verified(row)
        ]
        if verified_reads:
            labels = list(
                dict.fromkeys(f"{row.get('tool_id')}.{row.get('action')}" for row in verified_reads)
            )
            lines.append(
                f"已核验的只读结果 {len(verified_reads)} 项："
                + "、".join(labels[:8])
                + ("…" if len(labels) > 8 else "")
                + "。写入结果仍需核对。"
            )
        base = str(result.get("output") or "").strip()
        if base and base != notice and "本轮运行尚未完成" not in base:
            lines.append("中断前模型答复（未经回执核对）：\n" + base)
        output = "\n".join(lines)
        result.update(
            exit_status="unknown",
            execution_state="unknown",
            reconciliation_required=True,
            needs_verification=True,
            retryable=False,
            error=notice,
            output=output,
        )
        return "blocked"
    if states & WAITING_STATES:
        waiting = [row.get("receipt") or {} for row in rows if receipt_state(row) in WAITING_STATES]
        clarification = next(
            (
                receipt["clarification"]
                for receipt in waiting
                if receipt.get("needs_user_input") is True
                and isinstance(receipt.get("clarification"), dict)
            ),
            None,
        )
        result.update(
            exit_status="waiting_user",
            execution_state="waiting_user",
            pending_approval=any(
                receipt.get("pending_approval", not receipt.get("needs_user_input"))
                for receipt in waiting
            ),
            output="业务任务正在等待审批或授权，尚未完成。",
        )
        if clarification is not None:
            question = str(clarification.get("question") or "请补充原任务信息")
            result.update(
                needs_user_input=True,
                clarification=copy.deepcopy(clarification),
                clarification_question=question,
                output=question,
            )
        return "waiting_user"
    if states & ACTIVE_STATES:
        result.update(
            exit_status="running", execution_state="running", output="业务任务仍在执行，尚未完成。"
        )
        return "running"
    if metadata.get("waiting_input"):
        question = str((metadata.get("waiting_input") or {}).get("question") or "请补充任务信息")
        result.update(
            exit_status="waiting_user",
            execution_state="waiting_user",
            needs_user_input=True,
            clarification_question=question,
            output=question,
        )
        return "waiting_user"
    verified_rows = [row for row in rows if receipt_verified(row, peers=rows)]
    report = metadata.get("goal_verification")
    if not isinstance(report, dict):
        report = {}
    reviewed_output = str(result.get("goal_response", result.get("output")) or "")
    coverage = goal_report_coverage(
        metadata.get("goal_contract"),
        rows,
        reviewed_output,
        metadata.get("goal_answers"),
        report,
    )
    if not hierarchy_report_verified(metadata, rows, report):
        coverage = {**coverage, "completed": False}
    result["goal_coverage"] = coverage
    unavailable_plan = result.pop("plan_unavailable", "")
    # Historic failures only cease to block when their *own* receipt proves
    # no side effect and the full original goal is independently verified.
    # A failed write with an unknown effect remains non-replayable.
    terminal_failures = [
        row
        for row in rows
        if receipt_state(row) in {"cancelled", "rejected"}
        or (receipt_state(row) == "failed" and row.get("read_only") is not True)
    ]
    result["verified_operations"] = bool(verified_rows) and all(
        (row.get("receipt") or {}).get("success") is not True or row in verified_rows
        for row in rows
    )

    if (
        any(row.get("read_only") is not True for row in verified_rows)
        and terminal_failures
        and not (
            coverage["completed"]
            and all(
                receipt_state(row) == "failed"
                and execution_result_proven_not_executed(row.get("receipt") or {})
                for row in terminal_failures
            )
        )
    ):
        # No-effect receipts alone do not authorize recovery of an unverified goal.
        # Receipt projection separately fences continuation on newly settled children.
        result.update(
            exit_status="partial",
            execution_state="partial",
            reconciliation_required=True,
            retryable=False,
            runtime_status=runtime_status,
            runtime_completed=False,
            error="部分业务写入已确认，后续操作未完成，须核对原任务回执",
            output="部分业务写入已确认，后续操作未完成；请核对原任务回执，勿重复提交。",
        )
        return "blocked"
    mode = str(coverage["mode"])
    if runtime_status != "completed" and (
        not coverage["completed"] or mode == "reply" or runtime_status in {"cancelled", "paused"}
    ):
        result.update(
            exit_status=runtime_status or "failed",
            execution_state="failed",
            runtime_status=runtime_status,
            runtime_completed=False,
            error=result.get("error") or "本轮运行尚未完成，未确认任务完成",
            output="本轮运行尚未完成，未确认任务完成。",
        )
        return "failed"
    if not coverage["completed"] and coverage.get("basis") == "receipts":
        read_failure = bool(rows) and all(row.get("read_only") is True for row in rows)
        message = read_failure_message(rows) if read_failure else "未取得完整的执行回执，任务未完成。"
        result.update(
            exit_status="failed", execution_state="failed", error=message, output=message,
            error_code="business_read_failed" if read_failure else "execution_receipt_missing",
        )
        return "failed"
    if not coverage["completed"]:
        feedback = str((report or {}).get("feedback") or "原始目标仍需逐项核对。")
        result.update(
            exit_status="goal_verification_required",
            execution_state="blocked",
            error="已执行动作不等于整体目标完成，原任务目标仍需核对",
            output=(
                unavailable_plan
                if unavailable_plan and report.get("error_code") == "plan_delivery_unavailable"
                else INCOMPLETE_GOAL_MESSAGE
            ),
            goal_response=reviewed_output,
            verification_feedback=feedback,
            retryable=isinstance(report, dict)
            and report.get("status") in {"needs_work", "unavailable"},
        )
        return "blocked"
    if mode == "reply" and not reviewed_output.strip():
        result.update(
            exit_status="empty_reply",
            execution_state="failed",
            error="模型轮次没有返回可交付的回复",
            output="本轮未返回可交付的回复。",
            runtime_status=runtime_status,
            runtime_completed=True,
        )
        return "failed"
    result["goal_response"] = reviewed_output
    if mode == "business" and (runtime_status != "completed" or not reviewed_output.strip()):
        result.update(
            output=f"已收到 {len(verified_rows)} 项成功的执行回执。",
            runtime_error=result.pop("error", ""),
            runtime_error_code=result.pop("error_code", ""),
        )
    result.update(
        ok=True,
        exit_status="completed" if mode == "business" else "reply_completed",
        execution_state="completed",
        business_completed=mode == "business",
        reply_completed=mode == "reply",
        runtime_status=runtime_status,
        runtime_completed=runtime_status == "completed",
    )
    return "completed"


def hierarchy_incomplete_update(hierarchy: dict[str, Any]) -> dict[str, Any]:
    return {
        "error_code": hierarchy.get("error_code") or "hierarchy_incomplete",
        "feedback": "层级任务仍有未核验目标；请继续原任务分解或执行，不能报告整体完成。",
        "pending_goal_node_ids": [
            key
            for key, node in hierarchy.get("nodes", {}).items()
            if not node.get("child_node_ids") and node.get("state") != "verified"
        ],
    }


def hierarchy_review_payload(
    hierarchy: dict[str, Any], rows: list[dict[str, Any]]
) -> tuple[dict[str, Any], str]:
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest

    task_hierarchy = {
        **{
            key: hierarchy[key]
            for key in ("version", "hierarchy_digest", "root_node_id", "all_business_verified")
        },
        "dependency_digest": canonical_digest(hierarchy["execution_dependencies"]),
        "nodes": {
            key: {
                **{field: node[field] for field in ("parent_node_id", "kind", "state")},
                "evidence_ids": sorted(
                    {row["child_run_id"] for row in rows if row.get("goal_node_id") == key}
                ),
            }
            for key, node in hierarchy["nodes"].items()
        },
    }
    rule = (
        "任务树是执行者提交的目标组织方式，不定义验收范围。逐层对照独立业务回执核验，"
        "再独立检查全部原始请求与约束；已核验子节点不能替代原始目标完整性判断。"
    )
    return task_hierarchy, rule


def revised_reader_calls(
    row: dict[str, Any],
    calls: list[Any],
    params: dict[str, Any],
    input_data: Any,
    revision: dict[str, Any],
    verified_files: set[Any],
) -> list[dict[str, Any]]:
    """Keep only current, independently checked reader calls for a revised child."""
    active = {
        (item.get("node_id"), item.get("tool_id"), item.get("action"))
        for item in revision.get("active_operations") or []
        if isinstance(item, dict)
    }
    excluded = revision.get("superseded_step_ids") or []
    original = (row.get("tool_id"), row.get("action"))
    return [
        call
        for call in calls
        if isinstance(call, dict)
        and original == ("employee", "execute")
        and params.get("employee_id") == "excel-full-read-employee"
        and isinstance(input_data, dict)
        and isinstance(input_data.get("file_path"), str)
        and input_data.get("file_path") in verified_files
        and call.get("status") == "completed"
        and call.get("step_id")
        and call["step_id"] not in excluded
        and (call.get("node_id"), call.get("tool_id"), call.get("action")) in active
        and (call.get("tool_id"), call.get("action")) == original
        and isinstance(call.get("params"), dict)
        and (call.get("params") or {}).get("employee_id") == params["employee_id"]
        and isinstance(call["params"].get("input"), dict)
        and ((call.get("params") or {}).get("input") or {}).get("file_path")
        == input_data["file_path"]
        and ((call.get("metadata") or {}).get("verification") or {}).get("status") == "verified"
    ]


def runtime_budget_stop_reason(metadata: dict[str, Any]) -> str:
    """Keep durable planning stops distinct from business verification failures."""
    for key in ("tool_call_limit", "model_call_limit"):
        reason = ((metadata or {}).get(key) or {}).get("reason")
        if reason in {
            "model_call_budget_exhausted",
            "tool_call_budget_exhausted",
            "tool_loop_detected",
        }:
            return str(reason)
    return ""


def write_goal_unmet(review: dict[str, Any]) -> bool:
    goals = ((review.get("review") or {}).get("goals")) or []
    return any(
        isinstance(goal, dict)
        and goal.get("kind") == "write"
        and goal.get("status") not in {"satisfied", "not_applicable"}
        for goal in goals
    )


def has_blocking_receipt(
    rows: list[dict[str, Any]],
    *,
    allow_verified_writes: bool = False,
) -> bool:
    # Settled no-effect failures and verified reads leave room for correction.
    # Verified writes require a distinct missing goal bound to the current review.
    return any(
        receipt_state(row) not in {"missing", "skipped"}
        and not receipt_settled_failure(row)
        and not (
            (
                row.get("read_only") is True
                or (allow_verified_writes and row.get("read_only") is False)
            )
            and receipt_verified(row)
        )
        for row in rows
    )


def hierarchy_goal_feedback(hierarchy: dict[str, Any]) -> dict[str, Any]:
    """Project pending goals from the original hierarchy facts."""
    from app.domain.task_lifecycle.hierarchy import hierarchy_view

    page = hierarchy_view(hierarchy, limit=8)
    pending = [
        key
        for key, node in hierarchy["nodes"].items()
        if not node["child_node_ids"]
        and node["state"] != "verified"
        and not node.get("replacement_node_id")
    ]
    return {
        "feedback": "原任务层级尚未完成。调用 task_plan_read 和 task_plan_revise 按需细化或修订未执行目标，"
        "已证实没有业务效果的失败可保留原节点并用 replacements 关联替代节点；"
        "用 pending_goal_node_ids 按节点读取完整目标，按 next_offset 翻页；"
        "通过原工具入口执行就绪原子目标，仅在全部回执核验后提交完整结果。",
        "hierarchy_digest": hierarchy["hierarchy_digest"],
        "hierarchy_version": hierarchy["version"],
        "pending_goal_node_ids": pending,
        "pending_goal_count": len(pending),
        "hierarchy_page": {
            **{key: page[key] for key in ("total_nodes", "offset", "next_offset", "truncated")},
            "nodes": {
                key: {field: node[field] for field in ("parent_node_id", "kind", "state")}
                for key, node in page["nodes"].items()
            },
        },
        "completed_goal_node_ids": [
            key for key, node in hierarchy["nodes"].items() if node["state"] == "verified"
        ],
        "constraints": "保留已执行任务及原回执；不重做已完成或未知写入。"
        "原始目标、权限、审批、全局预算及递归限制继续生效，达到限制保持未完成。",
        "required_channel": "host_tools",
    }
