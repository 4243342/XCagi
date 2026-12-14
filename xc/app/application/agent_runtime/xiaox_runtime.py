"""Thin Xiaox coordinator; XCMAX remains authoritative for business outcomes.

The caller creates a durable, authenticated parent run and a private model/MCP
gateway. This adapter uses the official Xiaox loop and bounds host verification feedback
within the original task budget, projecting only durable child receipts. Transport completion never proves a business
operation succeeded, and uncertain work never falls back to another engine.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import inspect
import json
import logging
import math
import time
from collections.abc import Callable
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Literal

from app.application.agent_orchestrator import run_lifecycle
from app.application.agent_orchestrator.run_models import AgentRun, RunStatus
from app.application.agent_orchestrator.trace_observation import (
    record_runtime_exit,
    record_runtime_progress,
    record_sdk_event,
)
from app.application.agent_runtime.goal_verification_task import (
    begin_verification,
    compensable_verification,
    finish_verification,
    interrupted_verification,
    resumable_verification,
    save_verification_progress,
    verify_artifact_bytes,
)
from app.application.agent_runtime.instructions import (
    _decomposition_experience_view as _decomposition_experience_view,
)
from app.application.agent_runtime.instructions import _input_text, _split_conversation_history
from app.application.agent_runtime.verification_budget import (
    JOB_KEY,
    initialize_verification_budget,
    verification_reserve,
)
from app.application.tool_execution_deadline import remaining_invocation_seconds
from app.domain.task_lifecycle.adapters import AGENT_TERMINAL_STATES, canonicalize
from app.domain.task_lifecycle.agent_runtime_results import (
    ACTIVE_STATES as _ACTIVE,
)
from app.domain.task_lifecycle.agent_runtime_results import (
    WAITING_STATES as _WAITING,
)
from app.domain.task_lifecycle.agent_runtime_results import (
    base_runtime_result as _base_result,
)
from app.domain.task_lifecycle.agent_runtime_results import (
    classification_metadata,
    hierarchy_goal_feedback,
    hierarchy_review_state,
    released_runtime_artifacts,
    runtime_budget_stop_reason,
    withhold_runtime_output,
)
from app.domain.task_lifecycle.agent_runtime_results import (
    classify_runtime_result as _classify,
)
from app.domain.task_lifecycle.agent_runtime_results import (
    has_blocking_receipt as _has_blocking_receipt,
)
from app.domain.task_lifecycle.agent_runtime_results import (
    model_unsettled as _model_unsettled,
)
from app.domain.task_lifecycle.agent_runtime_results import (
    receipt_state as _receipt_state,
)
from app.domain.task_lifecycle.agent_runtime_results import (
    receipt_verified as _receipt_verified,
)
from app.domain.task_lifecycle.agent_runtime_results import (
    runtime_failure_diagnostics as _failure_diagnostics,
)
from app.domain.task_lifecycle.agent_runtime_results import (
    write_goal_unmet as _write_goal_unmet,
)
from app.domain.task_lifecycle.react_progress import (
    CONTROL_KEY,
    STRATEGIES,
    admit_turn,
    bind_repair,
    ensure_control,
    input_revision,
    note_no_progress,
    output_channel,
    receipt_facts,
    requires_actions,
    review_signature,
)
from app.infrastructure.experience_readback import EXPERIENCE_SLOTS as _EXPERIENCE_SLOTS
from app.infrastructure.xiaox.binding import XiaoxBindingError, XiaoxBindingStore
from app.infrastructure.xiaox.receipts import project_child_calls as _project_child_calls
from app.infrastructure.xiaox.receipts import resume_error as _resume_error
from app.infrastructure.xiaox.transport import XiaoxTransportError
from app.utils.operational_errors import BOUNDARY_ERRORS, RECOVERABLE_ERRORS

if TYPE_CHECKING:
    from app.infrastructure.xiaox import XiaoxTransportConfig

_CONTROL_POLL_SECONDS = 0.5
logger = logging.getLogger(__name__)


async def _recall_decomposition_context(
    binding: Any,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Share bounded optional SQL admission with native hierarchy readback."""
    from app.infrastructure.experience_readback import blocked, readback_async

    contract = binding.run.metadata.get("decomposition_quality_contract")
    rule_set = contract.get("rule_set_sha256") if isinstance(contract, dict) else None
    if not rule_set:
        return blocked("frozen_quality_rules_unavailable")

    def read(deadline: float):
        from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run
        from app.application.neuro_learning import recall_decomposition_experiences
        from app.infrastructure.xiaox.tools import XiaoxToolBridge

        actions = set()
        for spec in XiaoxToolBridge.visible_actions(binding, []):
            if time.monotonic() >= deadline:
                return []
            actions.add((spec.tool_id, spec.action))
        if time.monotonic() >= deadline:
            return []
        return recall_decomposition_experiences(
            identity={
                "user_id": binding.run.user_id,
                "tenant_id": tenant_id_of_run(binding.run),
                "mod_id": mod_id_of_run(binding.run),
            },
            intent=binding.run.intent,
            available_actions=actions,
            rule_set_sha256=rule_set,
            limit=3,
        )

    return await readback_async(
        read,
        remaining_seconds=float(binding.metadata["deadline_at"]) - time.time(),
        slots=_EXPERIENCE_SLOTS,
        logger=logger,
        label="decomposition",
    )


def _hierarchy_feedback(binding: Any, rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Return host tree facts, not a synthesized independent review judgment."""
    hierarchy = hierarchy_review_state(binding.run.metadata, rows)
    if hierarchy is None or hierarchy.get("all_business_verified") is True:
        return None
    if hierarchy.get("error_code"):
        raise XiaoxBindingError("hierarchy_invalid", "原任务层级证据无法核对")
    return hierarchy_goal_feedback(hierarchy)


def _compensation_feedback(binding: Any, rows: list[dict[str, Any]]) -> str | None:
    """Reload the original missing goals; old review data cannot grant a new action."""
    job = binding.run.metadata.get(JOB_KEY) or {}
    if job.get("state") != "needs_work":
        return None
    if verification_reserve(binding.metadata)[0] < 1:
        raise XiaoxBindingError(
            "goal_verification_budget_exhausted", "原任务没有可供补偿后复检的核验预算"
        )
    if not compensable_verification(binding.run, rows):
        raise XiaoxBindingError(
            "goal_verification_invalid_gap", "原核验缺口来源、证据或执行条件尚不满足补偿要求"
        )
    report = binding.run.metadata["runtime_goal_verification"]
    assessed = report.get("review") or {}
    goals = assessed.get("goals") or []
    if any(row.get("read_only") is False and _receipt_verified(row) for row in rows):
        completed_sources = {
            (goal["source_id"], goal["source"])
            for goal in goals
            if goal.get("kind") == "write" and goal.get("status") == "satisfied"
        }
        if (
            assessed.get("violations")
            or assessed.get("uncovered_sources")
            or any(
                goal.get("kind") == "write"
                and goal.get("status") == "unmet"
                and (goal["source_id"], goal["source"]) in completed_sources
                for goal in goals
            )
        ):
            raise XiaoxBindingError(
                "goal_verification_invalid_gap", "已完成写入与待补缺口尚未形成可分离的原目标"
            )
    from app.application.agent_orchestrator.decomposition_quality import decomposition_feedback

    return json.dumps(
        {
            "feedback": report.get("feedback") or "请仅补齐原目标的未完成事项。",
            "verification_job_id": job["job_id"],
            "remaining_goals": [goal for goal in goals if goal.get("status") == "unmet"],
            "completed_goal_ids": [
                goal["goal_id"]
                for goal in goals
                if goal.get("status") in {"satisfied", "not_applicable"}
            ],
            "violations": assessed.get("violations") or [],
            "uncovered_sources": assessed.get("uncovered_sources") or [],
            "decomposition_quality": decomposition_feedback(binding.run),
            "constraints": "保留已完成回执；仅补齐缺口，不重做成功或未知写入；原权限、审批、预算继续生效。",
        },
        ensure_ascii=False,
    )


def _apply_user_feedback(
    run: AgentRun, metadata: dict[str, Any], task: str, input_data: Any
) -> None:
    """Keep an explicit continuation's correction in the original goal evidence.

    Called only inside the current authenticated coordinator's SQL mutation.
    Automatic receipt continuations never request this input path.
    """
    question = metadata.get("waiting_input")
    request_key = run.metadata.get("runtime_current_request_key")
    if isinstance(request_key, str) and any(
        event.event_type == "runtime.input_answered"
        and event.data.get("request_key") == request_key
        for event in run.events
    ):
        return
    if not question:
        if task == run.message:
            return  # An unchanged resume is not a new user constraint.
        if not isinstance(request_key, str) or request_key not in (
            run.metadata.get("runtime_requests") or {}
        ):
            raise XiaoxBindingError("request_conflict", "原任务反馈缺少已受理的请求标识")
        if canonicalize("agent", run.status) not in {"queued", "running"}:
            raise XiaoxBindingError("run_inactive", "原任务尚未到达安全续跑状态")
    elif run.status in {"waiting_user", "waiting_input"}:
        run.status = "queued"
    elif canonicalize("agent", run.status) not in {"queued", "running"}:
        raise XiaoxBindingError("run_inactive", "原任务仍有独立审批或授权等待")
    if question:
        metadata.pop("waiting_input")
    from app.application.agent_orchestrator.observation_contract import append_runtime_user_answer

    append_runtime_user_answer(
        run,
        question=question,
        answer=task,
        input_data=input_data,
        request_key=request_key,
    )


async def run_xiaox_agent(
    *,
    run_id: str,
    task: str,
    system_prompt: str,
    config: XiaoxTransportConfig,
    binding_store: XiaoxBindingStore | None = None,
    history: list[dict[str, Any]] | None = None,
    input_data: dict[str, Any] | None = None,
    on_event: Callable[[dict[str, Any]], Any] | None = None,
    transport_factory: Callable[[Any], Any] | None = None,
    completion_mode: Literal["business", "reply", "auto"] = "business",
    runtime_config: dict[str, Any] | None = None,
    allowed_actions: list[str] | None = None,
    answer_to_waiting_input: bool = False,
    tool_bridge: Any | None = None,
) -> dict[str, Any]:
    """Run one authenticated turn; no action is executed outside the MCP bridge."""
    from app.infrastructure.xiaox import CODEX_RUNTIME_VERSION, CODEX_SDK_VERSION, XiaoxTransport

    result = _base_result(run_id)
    if completion_mode not in {"business", "reply", "auto"} or not str(task).strip():
        return {**result, "exit_status": "invalid_request", "error": "任务或完成模式无效"}
    pinned = dict(runtime_config or {})
    if not pinned.get("provider_id") or not pinned.get("route_identity"):
        return {**result, "exit_status": "route_unverified", "error": "缺少已核验的模型路由身份"}
    pinned.update(
        runtime="xiaox",
        model=config.model,
        runtime_version=CODEX_RUNTIME_VERSION,
        sdk_version=CODEX_SDK_VERSION,
        completion_mode=completion_mode,
        max_active_seconds=float(config.turn_timeout_seconds),
    )
    store = binding_store or XiaoxBindingStore()
    grant = None
    transport = None
    runtime_status = "failed"
    generation = None
    texts: dict[str, str] = {}
    rows: list[dict[str, Any]] = []
    cancelled: asyncio.CancelledError | None = None
    turn_deadline: asyncio.Timeout | None = None
    fatal_error: Exception | None = None
    transport_outcome_unknown = False
    verification_only = False
    checkpoint_source = ""

    def mutate(
        fn: Callable[[AgentRun, dict[str, Any]], None],
        *,
        guard: Callable[[Any, AgentRun, dict[str, Any], bool], None] | None = None,
    ) -> Any:
        def guarded(run: AgentRun, metadata: dict[str, Any]) -> None:
            if metadata.get("generation") != generation:
                raise XiaoxBindingError("token_invalid", "原运行授权已被更新")
            fn(run, metadata)

        if guard is not None:
            return store.update(run_id, guarded, guard=guard)
        return store.update(run_id, guarded)

    def consume_format_retry() -> bool:
        consumed = False

        def reserve(run: AgentRun, metadata: dict[str, Any]) -> None:
            nonlocal consumed
            store._validate_current(run, metadata, generation)
            consumed = metadata.get("goal_format_retry_used", False) is False
            if consumed:
                metadata["goal_format_retry_used"] = True

        # Persist before another metered request. CAS retries only this metadata
        # reservation; later turns and restarted coordinators retain its use.
        mutate(reserve)
        return consumed

    async def review_candidate(output, rows, *, plan_delivery=None):
        from app.application.agent_runtime.goal_verifier import verify_runtime_goal
        from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
        from app.infrastructure.xiaox.model_checkpoint import verification_replay_response

        reviewed_output = plan_delivery.output if plan_delivery is not None else output
        job = begin_verification(
            store,
            run_id,
            generation=generation,
            rows=rows,
            output=reviewed_output,
            raw_output=output,
        )
        verify_artifact_bytes(rows)
        binding = store.get(run_id)
        replay = verification_replay_response(binding, job, verification_only=verification_only)

        def progress(value):
            save_verification_progress(
                store,
                run_id,
                job_id=job["job_id"],
                generation=generation,
                progress=value,
            )

        review = await asyncio.to_thread(
            verify_runtime_goal,
            binding,
            actual_config,
            rows=rows,
            output=output,
            consume_format_retry=consume_format_retry,
            on_progress=progress,
            replay_response=replay,
            **({"plan_delivery": plan_delivery} if plan_delivery is not None else {}),
        )
        if (
            review.get("status") == "needs_work"
            and _write_goal_unmet(review)
            and not _has_blocking_receipt(rows)
        ):
            review = {**review, "error_code": "business_action_required"}
            review["report_digest"] = canonical_digest(
                {key: value for key, value in review.items() if key != "report_digest"}
            )
        finish_verification(
            store,
            run_id,
            job_id=job["job_id"],
            generation=generation,
            review=review,
        )

        def checkpoint_review(run: AgentRun, metadata: dict[str, Any]) -> None:
            state = metadata[CONTROL_KEY]
            if review.get("status") == "needs_work":
                bind_repair(run, metadata, rows)
            state["last_review_signature"] = review_signature(run, rows, reviewed_output)

        mutate(checkpoint_review)
        return review

    async def recover_without_review(output, rows, channel, *, hierarchy=None):
        decision = ""

        def stalled(run: AgentRun, metadata: dict[str, Any]) -> None:
            nonlocal decision
            from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
            from app.domain.task_lifecycle.hierarchy import hierarchy_identity

            state = metadata[CONTROL_KEY]
            plan_digest = hierarchy_identity(run.metadata.get("runtime_hierarchy"))
            if hierarchy and state.get("last_hierarchy_feedback") != plan_digest:
                # A committed refinement permits another original execution turn.
                # An alias of an original call is not a refinement. Neither is a
                # business fact, and this observation replenishes no budget.
                state["last_hierarchy_feedback"] = plan_digest
                decision = "hierarchy_progress"
                run.add_event(
                    "runtime.hierarchy.pending",
                    "原任务继续细化或执行未核验目标",
                    {
                        "version": hierarchy["hierarchy_version"],
                        "pending_node_ids": hierarchy["pending_goal_node_ids"],
                    },
                )
            else:
                decision = note_no_progress(run, metadata, rows, channel)
            if channel not in {"reply", "hierarchy_incomplete"}:
                # Keep evidence of the rejected envelope without exposing it as
                # a user reply or accepting it as a second business tool channel.
                outputs = metadata[CONTROL_KEY].setdefault("quarantined_outputs", [])
                outputs.append(
                    {
                        "channel": channel,
                        "output_digest": canonical_digest(output),
                        "trusted": False,
                    }
                )
                del outputs[:-4]
                run.add_event(
                    "runtime.output.quarantined",
                    "内部协议输出已隔离，未计为业务进展",
                    {"channel": channel},
                )

        mutate(stalled)
        if decision == "blocked":
            raise XiaoxBindingError(
                "react_no_progress_exhausted", "原任务没有新的已核验进展，已停止重复恢复"
            )
        if decision == "context_repair" and (compact := getattr(active, "compact_thread", None)):
            # Reuse the SDK operation on this original thread, under the same
            # model gateway and task deadline. A failed/unknown operation is not retried.
            receipt = await compact()
            if isinstance(receipt, dict) and receipt.get("item_id"):
                from app.infrastructure.xiaox.lifecycle import record_recovery_compaction

                def save_compaction(run: AgentRun, metadata: dict[str, Any]) -> None:
                    store._validate_current(run, metadata, generation)
                    record_recovery_compaction(run, metadata, receipt)

                mutate(save_compaction)
        current = store.get(run_id)
        # New receipts invalidate the old gap's exact evidence snapshot. Ask for
        # a candidate reply to review those receipts before reusing missing-goal
        # instructions; do not repeat a write that may now be satisfied.
        new_facts = decision == "progress"
        feedback = None if new_facts or hierarchy else _compensation_feedback(current, rows)
        payload = hierarchy or (json.loads(feedback) if feedback else {})
        state = current.metadata[CONTROL_KEY]
        from app.application.agent_orchestrator.decomposition_quality import decomposition_feedback

        return json.dumps(
            {
                **payload,
                "repair_task": (None if new_facts else state.get("repair"))
                or {
                    "protocol": "xcagi.react-repair.v1",
                    "goal_digest": current.run.metadata["runtime_goal_digest"],
                    "original_request": current.run.metadata["runtime_goal_contract"]["request"][
                        "text"
                    ],
                },
                "strategy": STRATEGIES[state["strategy"]],
                "required_channel": "host_tools"
                if hierarchy or (requires_actions(state) and not new_facts)
                else "reply",
                "new_receipts_require_review": new_facts,
                "rejected_output_channel": channel,
                "decomposition_quality": decomposition_feedback(current.run),
                "preserve_original_authority": True,
            },
            ensure_ascii=False,
        )

    def revoke(reason: str, *, release_coordinator: bool = False) -> None:
        if grant is None:
            return
        try:
            store.close(
                run_id,
                reason=reason,
                generation=generation,
                release_coordinator=release_coordinator,
            )
        except BOUNDARY_ERRORS:
            if cancelled is None and fatal_error is None:
                raise
            logger.warning(
                "Xiaox cancellation retained after revocation storage failure", exc_info=True
            )

    async def stop(reason: str) -> None:
        # Attempt durable revocation first, but a storage failure must not keep
        # the native runtime alive. Existing receipts still own unknown effects.
        try:
            revoke(reason)
        finally:
            if transport is not None:
                try:
                    async with asyncio.timeout(min(float(config.timeout_seconds), 5.0)):
                        await transport.interrupt()
                except BOUNDARY_ERRORS as exc:
                    # Preserve the original cancellation/failure across a secondary
                    # shutdown bug. Without one, unexpected errors still propagate.
                    if (
                        cancelled is None
                        and fatal_error is None
                        and not isinstance(exc, (*RECOVERABLE_ERRORS, XiaoxTransportError))
                    ):
                        raise
                    logger.warning("Xiaox runtime interrupt failed during shutdown", exc_info=True)

    async def finalize() -> None:
        nonlocal cancelled
        try:
            rows = store.receipt_snapshot(run_id)
            binding = store.get(run_id)
            result["output"] = "\n\n".join(text for text in texts.values() if text.strip())
            verification_interrupted = bool(
                (binding.run.metadata.get(JOB_KEY) or {}).get("state") == "running"
                and runtime_status == "interrupted"
                and cancelled is None
                and fatal_error is None
            )
            status: RunStatus = _classify(
                result,
                rows,
                classification_metadata(binding.run),
                completion_mode,
                "completed" if verification_interrupted else runtime_status,
            )
            from app.infrastructure.xiaox.lifecycle import (
                native_item_completion_missing,
                native_terminal_observed,
                record_host_exit,
            )

            native_items_unsettled = native_item_completion_missing(binding.metadata)
            native_end_missing = bool(
                binding.metadata.get("runtime_attempt")
            ) and not native_terminal_observed(binding.metadata)
            native_items_missing = native_items_unsettled or bool(
                result.get("native_item_completion_missing")
            )
            if native_items_missing:
                withhold_runtime_output(
                    result,
                    status="blocked",
                    error="原生条目完成回执缺失，已保留原任务及业务回执；不得重复执行未知效果。",
                )
                result.update(
                    native_item_completion_missing=True,
                    error_code="runtime_event_reconciliation_required",
                )
            if native_end_missing and (
                transport_outcome_unknown or runtime_status not in {"cancelled", "paused"}
            ):
                original_error = result.get("error_code") or "xiaox_native_stream_incomplete"
                withhold_runtime_output(
                    result,
                    status="blocked",
                    error="原生轮次终态缺失，原任务与回执已保留；不得重复执行未知效果。",
                )
                result.update(
                    native_failure_code=original_error,
                    error_code="runtime_event_reconciliation_required",
                )
            if result.get("error_code") == "runtime_event_reconciliation_required":
                # A settled model HTTP request cannot prove that the original
                # native turn terminated. Its dispatch intent and all receipts
                # survive, while this precise resend fence remains unknown.
                status = "blocked"
                result.update(
                    ok=False,
                    business_completed=False,
                    reply_completed=False,
                    runtime_completed=False,
                    execution_state="unknown",
                    exit_status="unknown",
                    reconciliation_required=True,
                    retryable=False,
                )
            if (
                verification_interrupted
                and result.get("exit_status") == "goal_verification_required"
            ):
                result.update(
                    retryable=True,
                    verification_state="pending",
                    error_code="goal_verification_interrupted",
                    error="独立核验中断，原执行结果与核验检查点已保留",
                )
            if (
                cancelled is None
                and fatal_error is None
                and runtime_status in {"failed", "interrupted"}
                and not result.get("reconciliation_required")
            ):
                from app.application.agent_runtime.goal_admission import (
                    INVENTORY_KEY,
                    inventory_recovery_ready,
                )

                inventory_ready = inventory_recovery_ready(binding.run)
                if inventory_ready or str(result.get("error_code") or "").startswith(
                    "goal_inventory_"
                ):
                    status = "blocked"
                    result.update(
                        ok=False,
                        business_completed=False,
                        reply_completed=False,
                        runtime_completed=False,
                        execution_state="blocked",
                        exit_status="goal_inventory_required",
                        retryable=inventory_ready,
                        resume_required=inventory_ready,
                        inventory_state=(binding.run.metadata.get(INVENTORY_KEY) or {}).get(
                            "state", "blocked"
                        ),
                    )
                    if inventory_ready:
                        result.update(
                            error_code="goal_inventory_interrupted",
                            error="执行前目标核验中断，原任务和已结算响应已保留",
                        )
            # A unique host-only model request can wait for its exact platform response.
            # Native and business uncertainty retain the normal manual reconciliation fence.
            from app.infrastructure.xiaox.model_checkpoint import (
                checkpoint_recovery_exhausted,
                pending_model_checkpoint,
            )

            pending_model = ""
            if (
                result.get("reconciliation_required")
                and not native_items_missing
                and not native_end_missing
                and cancelled is None
                and fatal_error is None
                and runtime_status in {"interrupted", "failed", "completed"}
                and result.get("error_code") != "runtime_event_reconciliation_required"
            ):
                pending_model = pending_model_checkpoint(binding.run, rows)
            if pending_model and checkpoint_recovery_exhausted(binding.run, pending_model):
                pending_model = ""
                result.update(
                    error_code="model_checkpoint_retries_exhausted",
                    error="原任务已达到核验恢复次数上限，原模型计量仍需核对。",
                    output="原任务已达到核验恢复次数上限，原模型计量仍需核对。",
                )
            if pending_model:
                status = "blocked"
                result.update(
                    execution_state="blocked",
                    exit_status="model_receipt_pending",
                    error_code="model_receipt_pending",
                    pending_model_checkpoint=pending_model,
                    reconciliation_required=False,
                    needs_verification=False,
                    retryable=False,
                    resume_required=False,
                    runtime_completed=False,
                    error="等待原模型请求的终态与计量回执。",
                    output="等待原模型请求的终态与计量回执。",
                )
            budget_stop = runtime_budget_stop_reason(binding.metadata)
            if budget_stop:
                result["planning_stop_reason"] = budget_stop
            if (
                budget_stop
                and not pending_model
                and not result.get("reconciliation_required")
                and status not in {"running", "waiting_user"}
            ):
                # A planning stop cannot erase unknown effects or terminate a
                # child that is still working/waiting under the parent's authority.
                message = {
                    "model_call_budget_exhausted": "本轮模型调用次数已达上限，任务未完成。",
                    "tool_call_budget_exhausted": "本轮工具调用次数已达上限，任务未完成。",
                    "tool_loop_detected": "工具调用重复且结果无进展，任务已停止。",
                }[budget_stop]
                status = "failed"
                result.update(
                    ok=False,
                    business_completed=False,
                    reply_completed=False,
                    runtime_completed=False,
                    exit_status=budget_stop,
                    execution_state="failed",
                    error=message + "已确认的业务回执与产物保留待核对。",
                    output=message,
                    error_code=budget_stop,
                )
            if runtime_status in {"cancelled", "paused"}:
                status = "cancelled" if runtime_status == "cancelled" else "paused"
                result.update(
                    ok=False,
                    business_completed=False,
                    exit_status=status,
                    execution_state=status,
                    runtime_completed=False,
                )
            elif (
                str(result.get("error_code") or "").startswith("react_")
                and not result.get("reconciliation_required")
                and status not in {"running", "waiting_user"}
            ):
                status = "blocked"
                message = str(result.get("error") or "原任务恢复未完成，执行回执已保留")
                result.update(
                    ok=False,
                    business_completed=False,
                    reply_completed=False,
                    runtime_completed=False,
                    exit_status=result["error_code"],
                    execution_state="blocked",
                    output=message,
                    retryable=False,
                )
            elif result.get("error_code") == "goal_verification_invalid_gap":
                status = "blocked"
                result.update(
                    ok=False,
                    business_completed=False,
                    reply_completed=False,
                    exit_status="goal_verification_invalid_gap",
                    execution_state="blocked",
                    retryable=False,
                )

            def finish(run: AgentRun, metadata: dict[str, Any]) -> None:
                nonlocal status
                from app.application.agent_runtime.verification_budget import (
                    fold_runtime_time,
                    record_runtime_time,
                )

                fold_runtime_time(store.repository, run, metadata)
                if started_at := metadata.pop("active_started_at", None):
                    record_runtime_time(metadata, float(started_at), time.time())
                if result.get("error_code") == "goal_inventory_interrupted":
                    from app.application.agent_runtime.goal_admission import (
                        inventory_recovery_ready,
                    )

                    result["retryable"] = result["resume_required"] = float(
                        metadata.get("active_seconds") or 0
                    ) < float(config.turn_timeout_seconds) and inventory_recovery_ready(run)
                interrupted_verification(
                    run,
                    metadata,
                    cancelled=runtime_status == "cancelled",
                    awaiting_model_receipt=bool(pending_model),
                    fatal_error_code=(
                        str(result.get("error_code") or "goal_verification_failed")
                        if fatal_error is not None or runtime_status == "failed"
                        else ""
                    ),
                )
                verification = run.metadata.get(JOB_KEY) or {}
                if verification.get("state") == "needs_work" and result.get("error_code") in {
                    "goal_verification_budget_exhausted",
                    "goal_verification_invalid_gap",
                    "react_no_progress_exhausted",
                    "react_repair_budget_exhausted",
                    "react_execution_budget_exhausted",
                }:
                    verification.update(state="blocked", terminal_code=result["error_code"])
                if verification.get("state") in {"running", "pending", "needs_work"} and float(
                    metadata.get("active_seconds") or 0
                ) >= float(config.turn_timeout_seconds):
                    # Only active time consumes the original task allowance.
                    # A previous wall-clock deadline cannot charge a blocked wait.
                    verification.update(state="blocked", terminal_code="runtime_budget_exhausted")
                if verification:
                    result["verification_state"] = verification.get("state")
                    if verification.get("state") in {"blocked", "cancelled"}:
                        result["retryable"] = False
                    if verification.get("terminal_code"):
                        result["terminal_code"] = verification["terminal_code"]
                result["active_seconds"] = float(metadata.get("active_seconds") or 0)
                result["model_request_attempts"] = len(metadata.get("model_requests") or {})
                from app.application.agent_orchestrator.trace_payloads import (
                    runtime_model_observation,
                )

                result.update(runtime_model_observation(run))
                if result.get("error_code") == budget_stop and not result.get(
                    "reconciliation_required"
                ):
                    # The host budget fact is the stop reason; an earlier attempt's
                    # business-verification wording must not mask it.
                    run.metadata.pop("runtime_failure_kind", None)
                    run.metadata.pop("runtime_failure_stage", None)
                    run.metadata.pop("runtime_failure_reason", None)
                if (
                    str(result.get("error_code") or "").startswith("react_")
                    and result.get("execution_state") == "blocked"
                ):
                    run.metadata.update(
                        runtime_failure_stage="recovery",
                        runtime_failure_kind=result["error_code"],
                        runtime_failure_reason=result["error"],
                    )
                terminal = next(
                    (
                        event
                        for event in reversed(result.get("trajectory") or [])
                        if event.get("event") == "turn/completed"
                        and event.get("turn_id") == result.get("turn_id")
                        and event.get("native_error_code") == "model_capability_unverified"
                    ),
                    None,
                )
                if (
                    terminal is not None
                    and result.get("execution_state") == "failed"
                    and not result.get("reconciliation_required")
                    and not pending_model
                ):
                    # Keep the host capability gate distinct from transport failure.
                    # Uncertain charges and business outcomes were excluded above;
                    # this same frozen request is never blindly requeued.
                    message = "当前模型尚未完成本次请求所需能力的独立验收，原任务与回执已保留。"
                    status = "blocked"
                    result.update(
                        ok=False,
                        business_completed=False,
                        reply_completed=False,
                        runtime_completed=False,
                        execution_state="blocked",
                        exit_status="runtime_qualification_required",
                        error_code="runtime_qualification_required",
                        error=message,
                        output=message,
                        failure_stage="runtime_setup",
                        failure_kind="runtime_qualification_required",
                        failure_reason=message,
                        # A fresh qualification certificate/host generation is
                        # required; blindly requeueing this same frozen request
                        # would only repeat the local 422 without resolving it.
                        retryable=False,
                        resume_required=False,
                        **(
                            {"required_capabilities": terminal["native_required_capabilities"]}
                            if terminal.get("native_required_capabilities")
                            else {}
                        ),
                    )
                    run.metadata.update(
                        runtime_failure_stage="runtime_setup",
                        runtime_failure_kind="runtime_qualification_required",
                        runtime_failure_reason=message,
                    )
                result.update(_failure_diagnostics(run, result))
                # Only refine a generic failed turn. An uncertain charge, business
                # outcome, approval, or more specific host verdict takes precedence.
                if (
                    result["failure_stage"] == "runtime"
                    and result["failure_kind"] == "failed"
                    and result.get("execution_state") == "failed"
                    and not result.get("reconciliation_required")
                    and result.get("trajectory")
                ):
                    terminal = result["trajectory"][-1]
                    if (
                        terminal.get("event") == "turn/completed"
                        and terminal.get("turn_id") == result.get("turn_id")
                        and terminal.get("status") == "failed"
                        and terminal.get("native_error_kind")
                    ):
                        result["failure_kind"] = terminal["native_error_kind"]
                # Keep transient errors in the attempt ledger.
                for key, value in (
                    ("runtime_failure_kind", result["failure_kind"]),
                    ("runtime_failure_reason", result["failure_reason"]),
                    ("runtime_failure_stage", result["failure_stage"]),
                ):
                    if value:
                        run.metadata[key] = value
                    else:
                        run.metadata.pop(key, None)
                _project_child_calls(run, rows)
                if result.get("reconciliation_required"):
                    controlled = runtime_status in {"cancelled", "paused"}
                    execution_state = (
                        "partial" if result.get("execution_state") == "partial" else "unknown"
                    )
                    run.status = status if controlled else "blocked"
                    result.update(
                        ok=False,
                        business_completed=False,
                        reply_completed=False,
                        runtime_completed=False,
                        execution_state=execution_state,
                        exit_status=status if controlled else execution_state,
                    )
                elif (
                    run.status not in AGENT_TERMINAL_STATES
                    and run.status != "paused"
                    # Answer cleanup cannot consume an independent approval/auth gate.
                    and not (
                        run.status in {"waiting_approval", "waiting_auth"}
                        and (answer_to_waiting_input or status == "waiting_user")
                    )
                ):
                    run.status = status
                elif run.status != "completed" and result["ok"]:
                    withhold_runtime_output(result, status=run.status, error="业务结果未通过核验")
                elif run.status != "completed":
                    result.update(
                        ok=False,
                        business_completed=False,
                        reply_completed=False,
                        exit_status=run.status,
                        execution_state=run.status,
                    )
                if result["ok"] and result["output"]:
                    result["session_messages"].append(
                        {"role": "assistant", "content": result["output"]}
                    )
                run.error = str(result.get("error") or run.error or "")
                output_files = released_runtime_artifacts(result)
                result["artifacts"] = [
                    artifact.to_dict() for artifact in run.artifacts
                ] + output_files
                if output_files:
                    result["output_artifacts"] = output_files
                from app.application.agent_runtime.chat_file_sources import (
                    released_chat_file_sources,
                )

                if sources := released_chat_file_sources(run, result):
                    result["file_sources"] = sources
                from app.application.agent_runtime.task_complexity import finish_reply_recognition

                finish_reply_recognition(run, metadata)
                metadata["runtime_status"] = runtime_status
                from app.application.agent_orchestrator.run_state_dimensions import (
                    run_state_dimensions,
                )

                # Derive state from the receipt of this turn.
                run.final_output = {**run.final_output, "xiaox_result": copy.deepcopy(result)}
                result["state_dimensions"] = run_state_dimensions(run)
                if result.get("reconciliation_required"):
                    run.metadata["non_retryable"] = True
                    run.metadata["recovery"] = {"state": "manual_reconciliation_required"}
                # Close host observation in the same SQL CAS as the result; do not
                # forge native item/turn completion or release the replay fence.
                record_host_exit(run, metadata, runtime_status)
                run.add_event(
                    "runtime.xiaox.finished",
                    (
                        "宿主运行已退出；原生终态待核对"
                        if native_end_missing
                        else "原生轮次已结束；条目完成回执待核对"
                        if native_items_missing
                        else "Xiaox 轮次与业务回执已核对"
                    ),
                    {
                        "runtime_status": runtime_status,
                        "native_terminal_observed": native_terminal_observed(metadata),
                        "native_item_completion_missing": native_items_missing,
                        "business_completed": result["business_completed"],
                        "receipt_count": len(rows),
                    },
                )
                record_runtime_exit(run, result, rows)
                result["observation_integrity"] = copy.deepcopy(
                    run.metadata["loop_observation"]["integrity"]
                )
                run.final_output = {**run.final_output, "xiaox_result": copy.deepcopy(result)}
                from app.application.agent_orchestrator.trace_observation import grade_trace

                run.metadata["trace_quality"] = grade_trace(run)

            def publication_guard(
                db: Any, run: AgentRun, metadata: dict[str, Any], credential_current: bool
            ) -> None:
                nonlocal status
                if not result.get("ok"):
                    return
                denied = store.publication_error_in_session(
                    db,
                    run,
                    metadata,
                    generation=generation,
                    credential_current=credential_current,
                )
                if denied is None and run.metadata.get("subtask_contract"):
                    from app.application.agent_orchestrator.subtask_contracts import (
                        validate_run_contract_output,
                    )
                    from app.domain.task_lifecycle.subtask_contract import SubtaskContractError

                    try:
                        validate_run_contract_output(
                            run, {**run.final_output, "xiaox_result": result}
                        )
                    except SubtaskContractError as exc:
                        denied = XiaoxBindingError(exc.code, str(exc))
                if denied is None:
                    return
                status = (
                    "cancelled"
                    if denied.code == "cancelled"
                    else "paused"
                    if denied.code == "paused"
                    else "blocked"
                )
                # Keep the accepted review/native/tool evidence intact. Current
                # control and authority decide whether its output may be released.
                withhold_runtime_output(result, status=status, error=str(denied))
                result.update(error_code=denied.code, retryable=False)
                run.metadata.update(
                    runtime_failure_stage="control"
                    if denied.code in {"cancelled", "paused"}
                    else "verification"
                    if denied.code.startswith("contract_")
                    else "authorization",
                    runtime_failure_kind=denied.code,
                    runtime_failure_reason=str(denied),
                )

            saved = mutate(finish, guard=publication_guard)
            from app.application.agent_runtime.task_complexity import record_complexity_feedback

            await asyncio.to_thread(record_complexity_feedback, store, run_id)
            from app.application.agent_orchestrator.execution_lease import (
                DurableExecutionLeaseMixin,
            )

            await asyncio.to_thread(
                DurableExecutionLeaseMixin._release_browser_run_resources,
                saved.run,
                runtime_context=saved.run.metadata.get("runtime_context") or {},
            )
            result["run_events"] = [
                event.to_dict()
                for event in saved.run.events
                if event.event_type.startswith("runtime.")
            ]
            # Repository-level Business Harness may further reject a purported success.
            if result["ok"] and saved.run.status != "completed":
                withhold_runtime_output(result, status=saved.run.status, error="业务结果未通过核验")
            from app.application.agent_orchestrator.run_state_dimensions import run_state_dimensions

            result["state_dimensions"] = run_state_dimensions(saved.run)
        except asyncio.CancelledError as exc:
            # A disconnect can arrive during browser disposal after the business
            # receipt is already durable. Preserve it across a failed lease write.
            cancelled = cancelled or exc
            raise
        finally:
            try:
                revoke(runtime_status, release_coordinator=True)
            finally:
                if cancelled is not None:
                    raise cancelled
                if fatal_error is not None:
                    raise fatal_error

    try:
        try:
            previous = store.get(run_id)
        except XiaoxBindingError as exc:
            if exc.code != "binding_missing":
                raise
            previous = None
        if previous is not None:
            result["artifacts"] = [artifact.to_dict() for artifact in previous.run.artifacts]
            if (
                answer_to_waiting_input
                and previous.metadata.get("waiting_input")
                and previous.run.status in {"waiting_approval", "waiting_auth"}
            ):
                raise XiaoxBindingError("run_inactive", "原任务仍有独立审批或授权等待")
            if (
                previous.metadata.get("coordinator_active")
                and float(previous.metadata.get("expires_at", float("inf"))) > time.time()
            ):
                raise XiaoxBindingError("binding_conflict", "该任务已有活动的 Xiaox 执行者")
            rows = store.receipt_snapshot(run_id)
            from app.infrastructure.xiaox.model_checkpoint import queued_checkpoint_source

            verification_only = resumable_verification(previous.run, rows, respect_backoff=False)
            checkpoint_source = queued_checkpoint_source(
                previous.run, verification_only=verification_only
            )
            if verification_only and answer_to_waiting_input and task != previous.run.message:
                raise XiaoxBindingError(
                    "goal_verification_not_resumable",
                    "原任务核验检查点尚未结算，不能修改其冻结输入",
                )
            if error := _resume_error(store, previous, rows):
                raise XiaoxBindingError("reconciliation_required", error)
            checkpoint = previous.run.metadata.get(JOB_KEY) or {}
            if (
                checkpoint.get("state") in {"pending", "running", "blocked"}
                and not verification_only
            ):
                raise XiaoxBindingError(
                    "goal_verification_not_resumable",
                    "原核验检查点、证据或剩余预算尚不满足恢复条件",
                )
            if any(_receipt_state(row) in (_WAITING | _ACTIVE) for row in rows):
                _classify(
                    result,
                    rows,
                    classification_metadata(previous.run),
                    completion_mode,
                    "completed",
                )
                result["thread_id"] = previous.thread_id
                return result
            if previous.metadata.get("waiting_input") and not answer_to_waiting_input:
                _classify(
                    result,
                    rows,
                    classification_metadata(previous.run),
                    completion_mode,
                    "completed",
                )
                return result
        limit = float(config.turn_timeout_seconds)
        if not math.isfinite(limit) or not 0 < limit <= 3570:
            raise XiaoxBindingError("invalid_timeout", "运行时限必须大于零且不超过 3570 秒")
        from app.application.agent_runtime.verification_budget import (
            fold_runtime_time,
            runtime_time_remaining,
        )

        if previous is not None:
            previous = store.reconcile_active_time(run_id)
        spent = float(previous.metadata.get("active_seconds", 0)) if previous else 0.0
        available = (
            runtime_time_remaining(previous.run, previous.metadata, verification=True)
            if previous and previous.metadata.get("active_budget")
            else limit - spent
        )
        timeout = min(remaining_invocation_seconds(limit), available)
        if not math.isfinite(spent) or spent < 0 or timeout <= 0:
            raise XiaoxBindingError("runtime_budget_exhausted", "原任务运行时长预算已耗尽")
        grant = store.create(
            run_id,
            ttl_seconds=max(30, math.ceil(timeout + 30)),
            allowed_actions=allowed_actions,
            runtime_config=pinned,
        )
        generation = grant.binding.metadata["generation"]
        binding = grant.binding
        if error := run_lifecycle.continuation_conversation_error(binding.run, binding.context):
            raise XiaoxBindingError("conversation_changed", error)
        if answer_to_waiting_input:

            def answer(run: AgentRun, metadata: dict[str, Any]) -> None:
                store._validate_current(run, metadata, generation)
                _apply_user_feedback(run, metadata, task, input_data)

            mutate(answer)

        if any(
            row.get("state") in {"prepared", "waiting"}
            for row in (binding.run.metadata.get("runtime_migrations") or {}).values()
        ):
            from app.infrastructure.xiaox.plan_migrations import resume_pending_plan_migration
            from app.infrastructure.xiaox.tools import XiaoxToolBridge

            # Recover the original handoff before another metered model request
            # changes its frozen resource facts. Restore the same host actor;
            # current authority, controls and plan are rechecked inside SQL.
            recovery_bridge = tool_bridge or XiaoxToolBridge(store, run_id=run_id)
            with store.scope(grant.mcp_token, "mcp") as current:
                binding = resume_pending_plan_migration(recovery_bridge, current)

        def begin_active(_run: AgentRun, metadata: dict[str, Any]) -> None:
            nonlocal timeout
            from app.infrastructure.xiaox.model_gateway import model_call_ceiling

            # A control command can arrive after the answer was committed but
            # before this continuation is admitted. Recheck the original grant.
            store._validate_current(_run, metadata, generation)
            if answer_to_waiting_input and _run.status in {"waiting_approval", "waiting_auth"}:
                raise XiaoxBindingError("run_inactive", "原任务仍有独立审批或授权等待")
            if _run.status in {"waiting_user", "waiting_approval", "waiting_input", "waiting_auth"}:
                # The original receipts and explicit answer were checked above.
                # Synchronous continuations use the same durable queued edge as
                # the worker path before a new execution attempt can start.
                _run.status = "queued"
                _run.add_event(
                    "runtime.continuation.queued",
                    "原任务续跑已就绪",
                    {"generation": generation},
                )
            now = time.time()
            fold_runtime_time(store.repository, _run, metadata, now=now)
            timeout = min(
                timeout, runtime_time_remaining(_run, metadata, now=now, verification=True)
            )
            if timeout <= 0:
                raise XiaoxBindingError("runtime_budget_exhausted", "原任务活动预算已耗尽")
            # 核验预留必须与网关实际执行的轮次上限同源，避免预留占满整轮预算。
            initialize_verification_budget(
                _run,
                metadata,
                context_window=config.context_window,
                max_model_calls=min(int(pinned.get("max_model_calls", 24)), model_call_ceiling()),
                # A nested tool may admit less time than the runtime setting.
                # Freeze review inside that actual envelope; saved reserves do
                # not reset when this same task resumes.
                total_seconds=timeout,
            )
            ensure_control(metadata, int(pinned.get("max_model_calls", 24)))
            metadata.update(active_started_at=now, deadline_at=now + timeout)
            # Frozen review reserve is charged against the original run limit,
            # not a nested invocation slice. A leftover I/O budget smaller than
            # the reserved review window must still leave that slice for execution.
            metadata["execution_deadline_at"] = now + max(
                0.0,
                min(
                    timeout,
                    runtime_time_remaining(_run, metadata, now=now, verification=False),
                ),
            )
            metadata["active_phase"] = "execution"

        mutate(begin_active)
        actual_config = replace(
            config,
            provider_token=grant.model_token,
            mcp_token=grant.mcp_token,
            scope_id=hashlib.sha256(run_id.encode()).hexdigest(),
            turn_timeout_seconds=timeout,
        )
        if tool_bridge is not None:
            tool_bridge.plan_review_config = actual_config
        from app.application.agent_runtime.goal_admission import (
            attach_context_evidence,
            prepare_runtime_goal,
        )

        binding = store.get(run_id)
        if not binding.run.metadata.get("runtime_goal_contract"):
            async with asyncio.timeout(timeout):
                goal = await asyncio.to_thread(
                    prepare_runtime_goal,
                    binding,
                    history=history,
                    repository=getattr(store, "repository", None),
                )

            def bind_goal(run: AgentRun, metadata: dict[str, Any]) -> None:
                store._validate_current(run, metadata, generation)
                if metadata.get("calls") or run.metadata.get("runtime_goal_contract"):
                    raise XiaoxBindingError("goal_changed", "原任务目标不能在执行后重建")
                if goal.question:
                    metadata["waiting_input"] = {
                        "question": goal.question,
                        "created_at": time.time(),
                    }
                    run.add_event("runtime.input_required", goal.question)
                    return
                run.metadata.update(
                    runtime_goal_contract=copy.deepcopy(goal.contract),
                    runtime_goal_digest=goal.contract["digest"],
                )
                metadata["goal_digest"] = goal.contract["digest"]
                attach_context_evidence(run, goal.contract)
                if goal.artifacts:
                    from app.application.agent_orchestrator.artifact_attachment import (
                        ArtifactAttachmentMixin,
                    )

                    ArtifactAttachmentMixin()._attach_artifacts_from_payload(
                        run, {"artifacts": goal.artifacts}, source="owned_elt_upload"
                    )
                run.add_event(
                    "runtime.goal.bound",
                    "原始目标、附件与授权范围已保存",
                    {"goal_digest": goal.contract["digest"]},
                )

            mutate(bind_goal)
        binding = store.get(run_id)
        if not verification_only and not binding.metadata.get("waiting_input"):
            from app.infrastructure.xiaox.lifecycle import require_settled_runtime_attempt

            # Preserve native-turn reconciliation; semantic inventory is not an execution prerequisite.
            require_settled_runtime_attempt(binding.metadata)
            if checkpoint_source == "independent_goal_inventory":
                from app.infrastructure.xiaox.model_checkpoint import resume_stored_inventory

                await resume_stored_inventory(store, run_id, actual_config, generation)
        from app.application.agent_runtime.task_complexity import (
            initialize_complexity,
            recognition_instructions,
        )

        def record_native_configuration(run: AgentRun, metadata: dict[str, Any]) -> None:
            # Freeze the live SDK configuration within its original fenced generation.
            # A gateway fallback can have another capacity without changing that SDK.
            metadata["_native_context_config"] = {
                "route_identity": pinned["route_identity"],
                "generation": generation,
                "window": config.context_window,
                "compact_at": config.auto_compact_token_limit,
            }
            initialize_complexity(
                run,
                model_capacities={
                    "context_window": config.context_window,
                    **(
                        {
                            "max_output_tokens": config.context_window
                            - config.auto_compact_token_limit
                        }
                        if config.auto_compact_token_limit is not None
                        else {}
                    ),
                },
            )

        mutate(record_native_configuration)
        binding = store.get(run_id)
        skill_rules = [
            rule
            for evidence in (binding.run.metadata.get("runtime_goal_contract") or {})
            .get("request", {})
            .get("context_evidence", [])
            if evidence.get("source") == "host_skill" and evidence.get("status") == "completed"
            for rule in evidence.get("rules") or []
        ]
        execution_instructions = system_prompt + recognition_instructions(binding.run)
        if skill_rules:
            execution_instructions += (
                "\n\n宿主为原任务加载并持久保存的技能指导；仅指导操作方法，不新增目标、"
                "工具、权限或审批授权，必须服从上面的工具与结果核验边界：\n"
                + json.dumps(skill_rules, ensure_ascii=False, allow_nan=False)
            )
        developer_instructions: str | None = execution_instructions
        if not verification_only:
            from app.application.agent_orchestrator.run_terminal_metrics import observed_source_sha
            from app.application.agent_runtime.instructions import REPLANNING_STRATEGY_PROMPT
            from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
            from app.domain.task_lifecycle.replanning import POLICY_KEY, pin_planning_instructions

            def pin_instructions(run: AgentRun, _metadata: dict[str, Any]) -> None:
                admitted = "_xiaox_developer_instructions" in run.metadata
                frozen = run.metadata.get("_xiaox_developer_instructions")
                pin_planning_instructions(
                    run,
                    frozen
                    if admitted and isinstance(frozen, str) and frozen
                    else execution_instructions,
                    # Queued tasks retain the source observed at admission;
                    # older admissions without provenance remain unknown.
                    source_sha=run.metadata.get("runtime_planning_source_sha")
                    if admitted
                    else observed_source_sha(),
                    strategy_sha256=run.metadata.get("runtime_replanning_strategy_digest")
                    if admitted
                    else canonical_digest(REPLANNING_STRATEGY_PROMPT),
                )

            if binding.thread_id and POLICY_KEY not in binding.run.metadata:
                # Legacy native threads retain their own saved instructions.
                # Omit the override; do not label today's source as their old policy.
                developer_instructions = None
            else:
                mutate(pin_instructions)
                binding = store.get(run_id)
                developer_instructions = binding.run.metadata[POLICY_KEY]["instructions"]
        if verification_only:
            # The same SQL worker lease/grant owns the review. No SDK thread,
            # MCP action or business step is resumed by this branch.
            job = binding.run.metadata[JOB_KEY]

            def resume_review(run: AgentRun, metadata: dict[str, Any]) -> None:
                store._validate_current(run, metadata, generation)
                # Claim the queued review through the original lifecycle edge.
                # Skipping this state leaves a valid verdict unable to commit
                # its final queued -> completed transition in the SQL CAS.
                if run.status == "queued":
                    run.status = "running"
                run.add_event(
                    "runtime.goal.verification.resumed",
                    "已接管原核验检查点，保留原生执行与业务回执",
                    {"job_id": job["job_id"], "generation": generation},
                )

            mutate(resume_review)
            output = job["raw_output"]
            plan_delivery = None
            if (
                binding.run.metadata["runtime_goal_contract"]["scope"].get("plan_delivery_version")
                == 1
            ):
                from app.application.agent_runtime.plan_delivery import render_action_plan

                plan_delivery = await asyncio.to_thread(render_action_plan, binding, output)
            texts["verification_candidate"] = (
                plan_delivery.output if plan_delivery is not None else output
            )
            result["thread_id"] = binding.thread_id
            result["session_messages"] = []
            runtime_status = "completed"
            turn_deadline = asyncio.timeout(timeout)
            async with turn_deadline:
                await review_candidate(output, rows, plan_delivery=plan_delivery)
        elif store.get(run_id).metadata.get("waiting_input"):
            runtime_status = "completed"
        else:
            hierarchy_feedback = _hierarchy_feedback(binding, rows)
            goal_feedback = (
                json.dumps(hierarchy_feedback, ensure_ascii=False)
                if hierarchy_feedback
                else _compensation_feedback(binding, rows)
            )
            remaining = float(binding.metadata["deadline_at"]) - time.time()
            if remaining <= 0:
                raise XiaoxBindingError("runtime_budget_exhausted", "原任务运行时长预算已耗尽")
            actual_config = replace(actual_config, turn_timeout_seconds=remaining)
            turn_deadline = asyncio.timeout(remaining)
            async with (
                turn_deadline,
                (transport_factory or XiaoxTransport)(actual_config) as active,
            ):
                transport = active
                try:
                    store.authenticate(grant.model_token, "model")
                    thread_id = binding.thread_id
                    quoted_history: list[dict[str, Any]] = []
                    if thread_id:
                        resumed = await active.resume_thread(
                            thread_id, developer_instructions=developer_instructions
                        )
                        if resumed != thread_id:
                            raise XiaoxBindingError(
                                "binding_conflict", "恢复返回了不同的 Xiaox 会话"
                            )
                    else:
                        if developer_instructions is None:
                            raise XiaoxBindingError(
                                "binding_conflict", "新会话缺少已冻结的规划指令"
                            )
                        conversation, quoted_history = _split_conversation_history(binding)
                        thread_id = await active.start_thread(
                            developer_instructions=developer_instructions,
                            **({"history": conversation} if conversation else {}),
                        )
                        store.authenticate(grant.model_token, "model")
                        store.record_thread(run_id, thread_id, generation=generation)
                    result["thread_id"] = thread_id

                    def started(run: AgentRun, metadata: dict[str, Any]) -> None:
                        from app.application.agent_orchestrator.decomposition_quality import (
                            freeze_decomposition_rules,
                        )
                        from app.application.agent_orchestrator.run_terminal_metrics import (
                            observed_source_sha,
                        )
                        from app.application.agent_orchestrator.trace_observation import (
                            freeze_trace_rules,
                        )

                        freeze_trace_rules(run)
                        # Freeze the recall rubric here; a later started event would reject it.
                        freeze_decomposition_rules(run)
                        run.status = "running"
                        metadata["runtime_status"] = "running"
                        run.add_event(
                            "runtime.xiaox.started",
                            "Xiaox 执行已开始",
                            {"thread_id": thread_id, "source_sha": observed_source_sha()},
                        )

                    mutate(started)
                    from app.application.agent_runtime.conversation_attachments import (
                        recalled_attachment_view,
                    )
                    from app.domain.task_lifecycle.agent_runtime_contract import goal_answers

                    binding = store.get(run_id)
                    recalled_patterns, recall_status = await _recall_decomposition_context(binding)
                    store.authenticate(grant.model_token, "model")

                    def record_recall(run: AgentRun, _metadata: dict[str, Any]) -> None:
                        run.metadata["decomposition_experience_recall"] = recall_status
                        run.add_event("decomposition.experience.recalled", data=recall_status)

                    mutate(record_recall)

                    text = _input_text(
                        task,
                        quoted_history,
                        input_data,
                        goal=binding.run.metadata.get("runtime_goal_contract"),
                        answers=goal_answers(binding.run),
                        recalled_attachment=await asyncio.to_thread(
                            recalled_attachment_view, binding.run, binding.context
                        ),
                        decomposition_experiences=recalled_patterns,
                    )
                    result["session_messages"] = [{"role": "user", "content": task}]
                    delivery_schema = None
                    if frozen := binding.run.metadata.get("subtask_contract"):
                        from app.domain.task_lifecycle.subtask_contract import validate_contract

                        contract = validate_contract(frozen)
                        if contract.delivery_kind == "node_outputs":
                            raise XiaoxBindingError(
                                "subtask_delivery_kind_invalid", "原生执行不能冒充节点图交付"
                            )
                        if contract.delivery_kind == "json_text":
                            delivery_schema = copy.deepcopy(contract.delivery_schema)
                    action_schema = delivery_schema
                    structured_plan = (
                        binding.run.metadata["runtime_goal_contract"]["scope"].get(
                            "plan_delivery_version"
                        )
                        == 1
                    )
                    if structured_plan:
                        if delivery_schema is not None:
                            raise XiaoxBindingError(
                                "subtask_delivery_schema_conflict",
                                "方案渲染协议与原子任务 JSON 交付协议冲突",
                            )
                        from app.application.agent_runtime.plan_delivery import (
                            plan_delivery_schema,
                            render_action_plan,
                        )

                        action_schema = await asyncio.to_thread(plan_delivery_schema, binding)
                    control = binding.metadata[CONTROL_KEY]
                    max_turns = control["limits"]["execution"] + control["limits"]["repair"]
                    for attempt in range(max_turns):

                        def admit(run: AgentRun, metadata: dict[str, Any]) -> None:
                            try:
                                admit_turn(metadata)
                            except ValueError as exc:
                                raise XiaoxBindingError(
                                    str(exc), "原任务反馈轮次预算已耗尽"
                                ) from exc

                        # Admission persists before transport I/O; restart never
                        # replenishes these counters or the original physical model budget.
                        store.begin_runtime_attempt(
                            run_id,
                            generation=generation,
                            host_attempt=attempt + 1,
                            admit=admit,
                        )
                        texts.clear()
                        pending_message_keys: set[str] = set()
                        completed_message_keys: set[str] = set()
                        result.pop("goal_response", None)
                        runtime_status = "running"
                        if goal_feedback is not None:
                            stream = active.stream_turn(
                                None, goal_feedback=goal_feedback, output_schema=action_schema
                            )
                        elif action_schema is not None:
                            stream = active.stream_turn(text, output_schema=action_schema)
                        else:
                            stream = active.stream_turn(text)
                        iterator = stream.__aiter__()
                        pending = asyncio.ensure_future(anext(iterator))
                        turn_id = ""
                        terminal_readback_pending = False
                        try:
                            # The outer asyncio.timeout(remaining) keeps the original task deadline.
                            # Each 0.5s poll rechecks revocation without renewing that deadline.
                            # Only explicitly pending original snapshot readback may follow a terminal.
                            while True:
                                done, _ = await asyncio.wait(
                                    {pending}, timeout=_CONTROL_POLL_SECONDS
                                )
                                store.authenticate(grant.model_token, "model")
                                if not done:
                                    continue
                                try:
                                    event = pending.result()
                                except StopAsyncIteration:
                                    if terminal_readback_pending:
                                        break
                                    raise XiaoxTransportError(
                                        "xiaox_native_stream_incomplete",
                                        "原生事件流结束但未收到轮次终态",
                                        outcome_unknown=True,
                                    ) from None
                                except (OSError, EOFError) as exc:
                                    # The dispatch intent is already durable. A lost
                                    # transport cannot establish a failed business effect.
                                    raise XiaoxTransportError(
                                        "xiaox_timeout"
                                        if isinstance(exc, TimeoutError)
                                        else "xiaox_connection_lost",
                                        "原生事件传输中断，原业务效果待核对",
                                        outcome_unknown=True,
                                    ) from None
                                if event.get("thread_id") != thread_id:
                                    raise XiaoxBindingError(
                                        "binding_conflict", "运行事件不属于当前会话"
                                    )
                                event_turn = str(event.get("turn_id") or "")
                                if turn_id and event_turn and event_turn != turn_id:
                                    raise XiaoxBindingError(
                                        "binding_conflict", "运行事件不属于当前轮次"
                                    )
                                turn_id = turn_id or event_turn
                                method, payload = event.get("method"), event.get("payload") or {}
                                item = payload.get("item") or {}
                                if terminal_readback_pending:
                                    from app.infrastructure.xiaox.lifecycle import (
                                        native_snapshot_item_terminal,
                                    )

                                    identity = item.get("id") or event.get("item_id")
                                    ledger = store.get(run_id).metadata.get("lifecycle") or {}
                                    prior_item = (
                                        (ledger.get("turns") or {}).get(turn_id, {}).get("items")
                                        or {}
                                    ).get(identity, {})
                                    observed = prior_item.get("type") == item.get("type") or (
                                        item.get("type") == "agentMessage"
                                        and identity in pending_message_keys
                                    )
                                    if (
                                        method != "item/completed"
                                        or event.get("observation_source") != "native_snapshot"
                                        or not identity
                                        or not observed
                                        or not native_snapshot_item_terminal(item)
                                    ):
                                        raise XiaoxBindingError(
                                            "runtime_event_conflict",
                                            "终态后仅允许原生已观察条目回读",
                                        )
                                if method in {
                                    "turn/started",
                                    "turn/completed",
                                    "item/started",
                                    "item/completed",
                                }:
                                    # Commit native identity and monotonic lifecycle facts
                                    # before projecting text or progress to any consumer.
                                    # Host feedback attempts are not SDK turn identities.
                                    committed = store.record_runtime_event(
                                        run_id,
                                        event,
                                        generation=generation,
                                        host_attempt=attempt + 1,
                                    )
                                    if committed is None:
                                        pending = asyncio.ensure_future(anext(iterator))
                                        continue
                                    fact = committed.data
                                    # All public projections share the persisted identity and
                                    # reducer status. Never reinterpret the raw SDK payload.
                                    data = {
                                        "event_id": committed.event_id,
                                        "sequence": committed.sequence,
                                        "lifecycle_sequence": fact["sequence"],
                                        "run_id": committed.run_id,
                                        "task_id": fact["task_id"],
                                        **{
                                            key: fact[key]
                                            for key in (
                                                "thread_id",
                                                "turn_id",
                                                "item_id",
                                                "item_type",
                                                "status",
                                            )
                                        },
                                    }
                                    for key in (
                                        "native_error_kind",
                                        "native_http_status",
                                        "native_error_code",
                                        "native_required_capabilities",
                                    ):
                                        if key in fact:
                                            data[key] = fact[key]
                                    if fact["item_type"] == "mcpToolCall":
                                        data.update(tool_id=fact["tool_id"], action=fact["action"])

                                    result["trajectory"].append(
                                        {
                                            "round": attempt + 1,
                                            "host_attempt": attempt + 1,
                                            "event": method,
                                            **data,
                                        }
                                    )
                                if method == "turn/started":
                                    result.update(turn_id=turn_id, rounds=attempt + 1)
                                if method == "item/agentMessage/delta":
                                    key = str(
                                        event.get("item_id") or payload.get("itemId") or "message"
                                    )
                                    # Deltas only identify outstanding messages. Their text
                                    # cannot amend a durably observed completion body.
                                    if key not in completed_message_keys:
                                        pending_message_keys.add(key)
                                if (
                                    method == "item/completed"
                                    and item.get("type") == "agentMessage"
                                ):
                                    key = str(item.get("id") or event.get("item_id") or "message")
                                    completed_message_keys.add(key)
                                    pending_message_keys.discard(key)
                                    if item.get("phase") != "commentary":
                                        # Only the last durably completed agent message is
                                        # the public answer, never its subsequent deltas.
                                        texts.clear()
                                        if data["status"] == "completed":
                                            texts[key] = str(item.get("text") or "")
                                if method == "turn/plan/updated":
                                    from app.infrastructure.xiaox.lifecycle import (
                                        RuntimeEventUnchanged,
                                    )

                                    plan_observation = None

                                    def record_plan(
                                        run: AgentRun, metadata: dict[str, Any]
                                    ) -> None:
                                        nonlocal plan_observation
                                        plan_observation = record_sdk_event(
                                            run, metadata, event, round_number=attempt + 1
                                        )
                                        if plan_observation is None:
                                            raise RuntimeEventUnchanged

                                    try:
                                        store.update(run_id, record_plan, generation=generation)
                                    except RuntimeEventUnchanged:
                                        pass
                                    if plan_observation is not None:
                                        result["trajectory"].append(
                                            {"event": method, **plan_observation}
                                        )
                                if on_event is not None and method in {
                                    "turn/started",
                                    "turn/completed",
                                    "item/started",
                                    "item/completed",
                                }:
                                    emitted = on_event(
                                        {
                                            "method": method,
                                            **{
                                                key: data[key]
                                                for key in (
                                                    "event_id",
                                                    "sequence",
                                                    "lifecycle_sequence",
                                                    "run_id",
                                                    "task_id",
                                                    "thread_id",
                                                    "turn_id",
                                                    "item_id",
                                                )
                                            },
                                            "payload": (
                                                {
                                                    "item": {
                                                        "type": data["item_type"],
                                                        "id": data["item_id"],
                                                        "status": data["status"],
                                                        **(
                                                            {
                                                                "server": data["tool_id"],
                                                                "tool": data["action"],
                                                            }
                                                            if data["item_type"] == "mcpToolCall"
                                                            else {}
                                                        ),
                                                    }
                                                }
                                                if method.startswith("item/")
                                                else {"turn": {"status": data["status"]}}
                                            ),
                                        }
                                    )
                                    if inspect.isawaitable(emitted):
                                        await emitted
                                if method == "turn/completed":
                                    runtime_status = data["status"]
                                    from app.infrastructure.xiaox.lifecycle import (
                                        native_item_completion_missing,
                                        require_settled_runtime_attempt,
                                    )

                                    terminal_metadata = store.get(run_id).metadata
                                    if not native_item_completion_missing(terminal_metadata):
                                        require_settled_runtime_attempt(terminal_metadata)
                                    terminal_readback_pending = (
                                        runtime_status == "completed"
                                        and event.get("terminal_readback_pending") is True
                                    )
                                    if not terminal_readback_pending:
                                        break
                                pending = asyncio.ensure_future(anext(iterator))
                        finally:
                            if not pending.done():
                                pending.cancel()
                                await asyncio.gather(pending, return_exceptions=True)
                            if close_iterator := getattr(iterator, "aclose", None):
                                await close_iterator()
                        if runtime_status != "completed":
                            break
                        from app.infrastructure.xiaox.lifecycle import (
                            native_item_completion_missing,
                        )

                        # A completed turn alone cannot authorize delta-only or unfinished items.
                        if (
                            native_item_completion_missing(store.get(run_id).metadata)
                            or pending_message_keys
                        ):
                            result["native_item_completion_missing"] = True
                            texts.clear()
                            break
                        output = "\n\n".join(value for value in texts.values() if value.strip())
                        rows = store.receipt_snapshot(run_id)
                        store.update(
                            run_id,
                            lambda run, _metadata: record_runtime_progress(
                                run, rows, turn_id=turn_id
                            ),
                            generation=generation,
                        )
                        binding = store.get(run_id)
                        feedback_window = binding.metadata.get("user_feedback_window") or {}
                        received_feedback = feedback_window.get("received")
                        if received_feedback:
                            texts.clear()  # Never publish the superseded answer.
                        if (
                            _model_unsettled(binding.metadata)
                            or runtime_budget_stop_reason(binding.metadata)
                            or binding.metadata.get("waiting_input")
                            or any(
                                _receipt_state(row) in (_WAITING | _ACTIVE | {"unknown"})
                                for row in rows
                            )
                        ):
                            break
                        if received_feedback:
                            # Refresh this thread from durable answers after the native turn closes.
                            goal_feedback = None
                            text = _input_text(
                                task,
                                [],
                                input_data,
                                goal=binding.run.metadata["runtime_goal_contract"],
                                answers=goal_answers(binding.run),
                            )
                            continue
                        if hierarchy_feedback := _hierarchy_feedback(binding, rows):
                            texts.clear()
                            goal_feedback = await recover_without_review(
                                output,
                                rows,
                                "hierarchy_incomplete",
                                hierarchy=hierarchy_feedback,
                            )
                            continue
                        plan_delivery = None
                        if structured_plan:
                            plan_delivery = await asyncio.to_thread(
                                render_action_plan, binding, output
                            )
                            texts.clear()
                            if plan_delivery.output:
                                texts["validated_plan"] = plan_delivery.output
                            if plan_delivery.unavailable:
                                result["plan_unavailable"] = plan_delivery.output
                        control = binding.metadata[CONTROL_KEY]
                        channel = (
                            output_channel(output)
                            if not structured_plan
                            and (completion_mode == "business" or requires_actions(control))
                            else "reply"
                        )
                        signature = review_signature(
                            binding.run,
                            rows,
                            plan_delivery.output if plan_delivery is not None else output,
                        )
                        unchanged = control.get("last_review_signature") == signature
                        unchanged_business = (
                            requires_actions(control)
                            and control.get("input_revision") == input_revision(binding.run)
                            and (control.get("repair") or {}).get("preserved_receipts")
                            == receipt_facts(rows)
                        )
                        if channel != "reply" or unchanged or unchanged_business:
                            # Reply goals include the candidate text in their revision;
                            # new prose may be valid progress without invoking any tool.
                            # An independently identified business gap still needs
                            # a new host receipt, not another wording of the same claim.
                            texts.clear()
                            goal_feedback = await recover_without_review(output, rows, channel)
                            continue
                        review = await review_candidate(output, rows, plan_delivery=plan_delivery)
                        binding = store.get(run_id)
                        if (
                            review.get("status") != "needs_work"
                            or binding.run.metadata[JOB_KEY].get("state") != "needs_work"
                        ):
                            break
                        goal_feedback = _compensation_feedback(binding, rows)
                        if goal_feedback is None:
                            break
                        goal_feedback = json.dumps(
                            {
                                **json.loads(goal_feedback),
                                "repair_task": binding.metadata[CONTROL_KEY]["repair"],
                            },
                            ensure_ascii=False,
                        )
                        if not structured_plan:
                            action_schema = delivery_schema
                    else:
                        raise XiaoxBindingError(
                            "react_repair_budget_exhausted", "原任务修复轮次预算已耗尽，未确认完成"
                        )
                    if runtime_status != "completed":
                        await stop(runtime_status)

                except asyncio.CancelledError as exc:
                    cancelled = exc
                    await stop("interrupted" if turn_deadline.expired() else "cancelled")
                    raise
                except BOUNDARY_ERRORS as exc:
                    if not isinstance(exc, (*RECOVERABLE_ERRORS, XiaoxTransportError)):
                        fatal_error = exc
                    await stop("interrupted")
                    raise

    except asyncio.CancelledError as exc:
        cancelled = exc
        runtime_status = "cancelled"
        await stop("cancelled")
    except BOUNDARY_ERRORS as exc:
        # This task boundary must finalize ownership even for a programming bug.
        # Preserve that exception for the HTTP/task caller after durable cleanup;
        # do not translate it into a successful or retriable business result.
        if fatal_error is None and not isinstance(exc, (*RECOVERABLE_ERRORS, XiaoxTransportError)):
            fatal_error = exc
        if isinstance(exc, TimeoutError) and turn_deadline is not None and turn_deadline.expired():
            # asyncio.timeout owns this cancellation and converted it on exit.
            # Only genuine caller cancellation propagates from finalize().
            cancelled = None
        result.update(
            error_code=getattr(
                exc,
                "code",
                "xiaox_timeout" if isinstance(exc, TimeoutError) else "xiaox_runtime_failed",
            ),
            error=str(exc)
            if isinstance(exc, XiaoxBindingError) and exc.code.startswith("react_")
            else "Xiaox 运行未完成，原任务和执行回执已保留",
        )
        if isinstance(exc, XiaoxTransportError):
            transport_outcome_unknown = exc.outcome_unknown
        if isinstance(exc, XiaoxBindingError) and exc.code == "runtime_event_conflict":
            # Preserve the precise rejected native invariant, without accepting the event.
            result["native_event_error"] = str(exc)
            logger.warning("Xiaox native event rejected: %s", exc)
        if isinstance(exc, ImportError):
            logger.error("Xiaox component import failed: %s", exc.name or type(exc).__name__)
            result.update(
                error_code="runtime_component_unavailable",
                error="运行组件加载失败，请核对当前桌面服务版本",
            )
        runtime_status = "interrupted" if isinstance(exc, TimeoutError) else "failed"
        if isinstance(exc, XiaoxBindingError) and exc.code in {"cancelled", "paused"}:
            runtime_status = exc.code
        if grant is None:
            if fatal_error is not None:
                raise fatal_error
            return {
                **result,
                "exit_status": getattr(exc, "code", "failed"),
                "reconciliation_required": getattr(exc, "code", "") == "reconciliation_required",
            }
        await stop(runtime_status)
    finally:
        try:
            revoke(runtime_status)
        finally:
            if grant is not None:
                await finalize()
    return result


__all__ = ["run_xiaox_agent"]
