"""Persist formal task outcomes on the existing run ledger."""

from __future__ import annotations

import copy
import logging
from collections.abc import Callable
from typing import Any

from sqlalchemy.exc import TimeoutError as SQLAlchemyTimeoutError

from app.application.agent_orchestrator.run_model_support import read_result_history
from app.application.agent_orchestrator.run_models import AgentRun
from app.application.agent_orchestrator.run_repository import AgentRunRepository
from app.domain.task_lifecycle.adapters import AGENT_TERMINAL_STATES, SUCCEEDED_STATES
from app.utils.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)
_DELIVERY_ERRORS: tuple[type[Exception], ...] = (SQLAlchemyTimeoutError, *RECOVERABLE_ERRORS)
_INTENT_ERRORS: tuple[type[Exception], ...] = (*_DELIVERY_ERRORS, TypeError, KeyError)


def _matches_delivery_event(run: AgentRun, receipt: dict[str, Any]) -> bool:
    event = next(
        (
            e
            for e in reversed(run.events)
            if e.event_type in {"runtime.memory_writeback", "runtime.memory_writeback.queued"}
        ),
        None,
    )
    if (
        event is None
        or not isinstance(event.data, dict)
        or event.run_id != run.run_id
        or receipt.get("run_id") != run.run_id
    ):
        return False
    if event.event_type == "runtime.memory_writeback.queued":
        if (
            receipt.get("memory_status") != "queued"
            or receipt.get("reason") != "terminal_delivery_queued"
            or not receipt.get("delivery_source_sha256")
        ):
            return False
    elif not any(
        receipt.get(key) == "unavailable" for key in ("memory_status", "conversation_status")
    ):
        return False
    identity = (
        "run_id",
        "task_id",
        "root_run_id",
        "turn_id",
        "tenant_id",
        "feedback_id",
        "delivery_source_sha256",
        "delivery_scope_sha256",
        "evidence_sha256",
    )
    if any(
        event.data.get(key) != receipt.get(key)
        for key in (*identity, "memory_status", "conversation_status", "reason")
    ):
        return False
    intent = next(
        (e for e in reversed(run.events) if e.event_type == "runtime.memory_writeback.queued"),
        None,
    )
    # A failed delivery is an acknowledgement, not new authorization. Retain
    # the source staged by this terminal attempt even after an earlier outage.
    # A safe task retry stages a newer intent without deleting prior evidence.
    if intent is not None or "delivery_source_sha256" in receipt:
        return bool(
            intent is not None
            and intent.run_id == run.run_id
            and isinstance(intent.data, dict)
            and intent.data.get("memory_status") == "queued"
            and intent.data.get("reason") == "terminal_delivery_queued"
            and intent.data.get("delivery_source_sha256")
            and all(intent.data.get(key) == receipt.get(key) for key in identity)
        )
    # Legacy failed receipts predate queued intents and keep their existing path.
    return True


def reconcile_unavailable_terminal_memory(
    *,
    repository: AgentRunRepository,
    cursor: dict[str, str],
    stopped: Callable[[], bool],
    limit: int = 30,
) -> int:
    """Deliver only explicit terminal intents or failed receipts, never backfill past tasks."""
    from sqlalchemy import case, cast, func, or_
    from sqlalchemy.dialects.postgresql import JSONB

    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.db.models.agent import AgentRunRecord

    if stopped() or not isinstance(repository, SQLAlchemyAgentRunRepository):
        return 0
    page_size = max(1, min(limit, 100))
    with repository.transaction(read_only=True) as db:
        payload = AgentRunRecord.payload_json
        phases = ("memory_status", "conversation_status")
        dialect = db.get_bind().dialect.name
        if dialect == "sqlite":
            valid = func.json_valid(payload) == 1
            safe = case((valid, payload), else_="{}")
            fields = [
                func.json_extract(safe, f"$.metadata.memory_feedback.{key}") for key in phases
            ]
        elif dialect == "postgresql":
            valid = func.pg_input_is_valid(payload, "jsonb")
            safe_jsonb = cast(case((valid, payload), else_="{}"), JSONB)
            fields = [
                func.jsonb_extract_path_text(safe_jsonb, "metadata", "memory_feedback", key)
                for key in phases
            ]
        else:
            return 0
        rows = (
            db.query(AgentRunRecord.run_id)
            .filter(
                AgentRunRecord.status.in_(AGENT_TERMINAL_STATES),
                AgentRunRecord.run_id > cursor.get("after", ""),
                or_(
                    fields[0].in_(("queued", "unavailable")),
                    fields[1] == "unavailable",
                    # Legacy non-strict JSON (e.g. NaN) is accepted by the run mapper.
                    ~valid
                    & payload.contains('"delivery_scope_sha256"')
                    & or_(
                        payload.contains('"unavailable"'),
                        payload.contains('"terminal_delivery_queued"'),
                    ),
                ),
            )
            .order_by(AgentRunRecord.run_id)
            .limit(page_size)
            .all()
        )
    updated = 0
    knowledge = RunKnowledge(repository)
    for (run_id,) in rows:
        if stopped():
            return updated
        cursor["after"] = run_id
        original = repository.get(run_id)
        if original is None or original.status not in AGENT_TERMINAL_STATES:
            continue
        receipt = original.metadata.get("memory_feedback")
        if not isinstance(receipt, dict) or not receipt.get("delivery_scope_sha256"):
            continue
        if not _matches_delivery_event(original, receipt):
            continue
        run = copy.deepcopy(original)
        knowledge._write_terminal_memory(run, retry=True)
        if run.metadata.get("memory_feedback") != receipt and repository.save_if_unchanged(
            run, original
        ):
            updated += 1
    if len(rows) < page_size:
        cursor.pop("after", None)
    return updated


def complexity_outcome_projection(run: AgentRun) -> dict[str, Any]:
    """Project original, independently verified SQL evidence; never invent labels.

    This function performs no I/O and is safe inside the existing run CAS. A
    successful business outcome does not prove a complexity label was correct.
    """
    from app.application.agent_runtime.goal_verification_task import _identity
    from app.application.agent_runtime.verification_budget import JOB_KEY, VERIFIER_VERSION
    from app.domain.task_lifecycle.agent_runtime_contract import (
        canonical_digest,
        goal_answers,
        goal_report_coverage,
        validate_runtime_goal,
    )
    from app.domain.task_lifecycle.agent_runtime_results import model_unsettled
    from app.domain.task_lifecycle.task_complexity import TASK_COMPLEXITY_PROTOCOL

    blocked = {"status": "blocked", "reason": "independent_evidence_unavailable"}
    try:
        assessment = run.metadata.get("task_complexity")
        if (
            run.status != "completed"
            or not isinstance(assessment, dict)
            or assessment.get("protocol") != TASK_COMPLEXITY_PROTOCOL
            or assessment.get("status") != "assessed"
            or assessment.get("level") not in {"C0", "C1", "C2", "C3", "C4", "C5"}
            or assessment.get("run_id") != run.run_id
            or assessment.get("goal_digest") != validate_runtime_goal(run)
            or not assessment.get("assessment_id")
            or not assessment.get("policy_version")
        ):
            return blocked
        history = [
            event.data.get("assessment")
            for event in run.events
            if event.event_type == "runtime.complexity.assessed"
        ]
        if not history or history[-1] != assessment:
            return {**blocked, "reason": "classification_event_mismatch"}
        runtime = run.metadata.get("xiaox_runtime") or {}
        job = run.metadata.get(JOB_KEY) or {}
        review = run.metadata.get("runtime_goal_verification") or {}
        calls = runtime.get("calls") or {}
        rows = [{"call_id": key, **call} for key, call in calls.items()]
        coverage = goal_report_coverage(
            run.metadata["runtime_goal_contract"],
            rows,
            job.get("output", ""),
            goal_answers(run),
            review,
        )
        if (
            model_unsettled(runtime)
            or job.get("state") != "verified"
            or not job.get("job_id")
            or not job.get("input_digest")
            or job.get("input_digest")
            != _identity(run, rows, job.get("output", ""))["input_digest"]
            or job.get("report_digest") != review.get("report_digest")
            or review.get("verifier_version") != VERIFIER_VERSION
            or any(
                job.get(key) != review.get(key)
                for key in ("goal_digest", "evidence_digest", "response_digest")
            )
            or not coverage["completed"]
        ):
            return blocked
        model_rows = [
            row
            for row in (runtime.get("model_requests") or {}).values()
            if row.get("state") == "completed"
            and row.get("purpose") == "verification"
            and row.get("verification_job_id") == job["job_id"]
            and row.get("verification_input_digest") == job["input_digest"]
            and row.get("verification_version") == VERIFIER_VERSION
            and isinstance(row.get("verification_response"), dict)
            and row.get("verification_response_digest")
            == canonical_digest(row["verification_response"])
        ]
        if not model_rows:
            return {**blocked, "reason": "settled_verifier_request_unavailable"}
        sample_id = canonical_digest(
            [run.run_id, assessment["assessment_id"], review["report_digest"]]
        )
        return {
            "status": "observed",
            "sample_id": sample_id,
            "run_id": run.run_id,
            "goal_digest": assessment["goal_digest"],
            "assessment_id": assessment["assessment_id"],
            "assessment_digest": canonical_digest(assessment),
            "policy_version": assessment["policy_version"],
            "level": assessment.get("level"),
            "strategy": assessment.get("strategy"),
            "goal_success": True,
            "business_success": True if coverage["mode"] == "business" else None,
            "verification_mode": coverage["mode"],
            "classification_verdict": "unlabelled",
            "verification_report_digest": review["report_digest"],
            "model_receipt_digest": canonical_digest(model_rows),
            "business_receipt_digest": canonical_digest(rows),
            "reassessments": len(history) - 1,
            "classification_sequence": [
                row.get("level") for row in history if isinstance(row, dict)
            ],
            "online_label_update": False,
        }
    except (TypeError, ValueError, KeyError, AttributeError):
        return blocked


def record_terminal_learning_feedback(run: AgentRun) -> None:
    """Observe committed terminal facts through the single SQL learning writer."""
    if run.status not in AGENT_TERMINAL_STATES:
        return
    try:
        from app.application.neuro_learning import record_verified_run_feedback

        record_verified_run_feedback(run_id=run.run_id, user_id=run.user_id)
    except _DELIVERY_ERRORS as exc:
        # The existing learner reconciles unacknowledged terminal source rows.
        # Never replay the original business operation to repair this projection.
        logger.warning("verified learning feedback deferred: %s", type(exc).__name__)


class RunKnowledge:
    def __init__(self, repository: AgentRunRepository) -> None:
        self.repository = repository

    def remember_run_outcome_for(self, run: AgentRun) -> None:
        """Write accepted results back through the existing memory namespace."""
        # Learning has its own durable acknowledgement. It remains active when
        # the optional memory/RAG projection is disabled or unavailable.
        record_terminal_learning_feedback(run)
        self.observe_complexity_outcome_for(run)
        try:
            # Uncertain adopted effects must withdraw advice even when they are
            # ineligible for success memory. Only committed SQL facts are used.
            self._propose_recovery_learning(run)
        except _DELIVERY_ERRORS:
            # The dispatcher reconciles recovery learning separately. The memory
            # observer must still verify its own original business and authority receipts.
            logger.warning("recovery learning observation deferred", exc_info=True)
        self._write_terminal_memory(run)

    @staticmethod
    def _memory_exclusion(run: AgentRun, report: dict[str, Any]) -> str:
        from app.domain.task_lifecycle.results import (
            execution_result_error,
            verification_supports_business_completion,
        )

        if run.status not in AGENT_TERMINAL_STATES:
            return "execution_not_terminal"
        if run.status == "timed_out" or (
            run.status in SUCCEEDED_STATES
            and (
                not verification_supports_business_completion(report)
                or execution_result_error(run.final_output)
            )
        ):
            return "result_not_verified"
        return ""

    @staticmethod
    def _memory_identity(
        run: AgentRun, report: dict[str, Any], ctx: dict[str, Any], task: dict[str, Any]
    ) -> tuple[str, dict[str, Any]]:
        from app.domain.task_lifecycle.agent_runtime_contract import (
            canonical_digest as canonical_hash,
        )

        summary = (
            RunKnowledge.run_outcome_summary(run)
            if run.status in SUCCEEDED_STATES
            else str(run.error or run.status)[:600]
        )
        keys = ("call_id", "status", "contract_sha256", "output_sha256", "evidence_sha256")
        evidence = canonical_hash([{key: row.get(key) for key in keys} for row in report["steps"]])
        feedback_id = canonical_hash([run.run_id, run.status, summary, evidence])
        metadata = {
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
        return summary, metadata

    @staticmethod
    def _delivery_source(run: AgentRun, ctx: dict[str, Any]) -> str:
        """Bind the original message and action names without copying them into the intent."""
        from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest

        scope = (
            "user_id",
            "actor_id",
            "local_user_id",
            "tenant_id",
            "mod_id",
            "active_mod_id",
            "memory_capture_enabled",
            "_conversation_revision",
        )
        return canonical_digest(
            [
                run.message,
                run.metadata.get("plan_revision"),
                {key: ctx[key] for key in scope if key in ctx},
                [
                    (call.step_id, call.call_id, call.tool_id, call.action, call.status)
                    for call in run.tool_calls
                ],
            ]
        )

    def stage_terminal_feedback(self, run: AgentRun) -> None:
        """Stage both observers in the terminal commit before any external delivery."""
        from app.application.agent_orchestrator.plan_selection_feedback import (
            stage_selection_learning,
        )

        stage_selection_learning(run)
        if run.status not in {"completed", "failed"} or read_result_history(run) is None:
            return
        try:
            from app.application.agent_orchestrator.result_verification import (
                summarize_verification,
            )
            from app.application.agent_runtime.pipeline import (
                agent_runtime_hooks_enabled,
                memory_capture_enabled,
            )

            ctx = run.metadata.get("runtime_context")
            task = run.metadata.get("task_context")
            if (
                not isinstance(ctx, dict)
                or not isinstance(ctx.get("_actor_authorization"), dict)
                or not agent_runtime_hooks_enabled()
                or not memory_capture_enabled(ctx)
                or not isinstance(task, dict)
                or not all(
                    isinstance(task.get(key), str) and task[key].strip()
                    for key in ("task_id", "root_run_id")
                )
            ):
                return
            report = summarize_verification(run)
            if self._memory_exclusion(run, report):
                return
            _, metadata = self._memory_identity(run, report, ctx, task)
            feedback = {
                **metadata,
                "delivery_source_sha256": self._delivery_source(run, ctx),
                "memory_status": "queued",
                "conversation_status": "queued"
                if ctx.get("session_id") or ctx.get("conversation_id")
                else "skipped",
                "remembered": False,
                "reason": "terminal_delivery_queued",
            }
        except _INTENT_ERRORS:
            logger.warning("terminal memory intent unavailable", exc_info=True)
            return
        run.add_event("runtime.memory_writeback.queued", "终态记忆待核对原授权后投递", feedback)
        run.metadata["memory_feedback"] = feedback

    def _write_terminal_memory(self, run: AgentRun, *, retry: bool = False) -> None:
        """Keep memory delivery independent of business execution and learning."""
        try:
            from app.application.agent_orchestrator.redecomposition import (
                recovery_learning_metadata,
            )
            from app.application.agent_orchestrator.result_verification import (
                summarize_verification,
            )
            from app.application.agent_runtime.pipeline import (
                agent_runtime_hooks_enabled,
                memory_capture_enabled,
                record_run_outcome,
            )
            from app.domain.task_lifecycle.agent_runtime_contract import (
                canonical_digest as canonical_hash,
            )

            if read_result_history(run) is None:
                return
            report = summarize_verification(run)
            completed = run.status in SUCCEEDED_STATES
            reason = self._memory_exclusion(run, report)
            if reason:
                run.add_event(
                    "runtime.memory_writeback",
                    "结果未完成或未通过核验，未写入成功记忆",
                    {"remembered": False, "status": str(run.status), "reason": reason},
                )
                return
            committed = self.repository.get(run.run_id)
            if committed is not None and read_result_history(committed) is None:
                return
            committed_report = summarize_verification(committed) if committed is not None else None
            if (
                committed is None
                or committed_report is None
                or committed.run_id != run.run_id
                or committed.user_id != run.user_id
                or committed.status != run.status
                or canonical_hash(committed.final_output) != canonical_hash(run.final_output)
                or canonical_hash(committed.metadata.get("plan_revision"))
                != canonical_hash(run.metadata.get("plan_revision"))
                or (completed and canonical_hash(committed_report) != canonical_hash(report))
            ):
                run.add_event(
                    "runtime.memory_writeback",
                    "终态回执尚未持久化，未写入结果记忆",
                    {
                        "remembered": False,
                        "status": str(run.status),
                        "reason": "terminal_receipt_not_committed",
                    },
                )
                return
            from app.application.agent_orchestrator.plan_selection_feedback import (
                propose_selection_learning,
            )

            if not retry:
                try:
                    propose_selection_learning(self.repository, run)
                except _DELIVERY_ERRORS:
                    logger.warning("selection learning observation deferred", exc_info=True)
                # A concurrent observer can stop or settle memory during selection.
                # Leave any changed source to the dispatcher on its next fresh scan.
                latest = self.repository.get(run.run_id)
                if latest is None or latest.user_id != run.user_id:
                    return
                if latest.to_dict() != committed.to_dict():
                    if "memory_feedback" in latest.metadata:
                        run.metadata["memory_feedback"] = copy.deepcopy(
                            latest.metadata["memory_feedback"]
                        )
                    return
                committed = latest
            runtime_context = committed.metadata.get("runtime_context")
            if runtime_context is not None and not isinstance(runtime_context, dict):
                return
            ctx = dict(runtime_context or {})
            previous = committed.metadata.get("memory_feedback") or {}
            if not isinstance(previous, dict):
                return
            staged = run.metadata.get("memory_feedback")
            if retry or (isinstance(staged, dict) and staged.get("memory_status") == "queued"):
                if previous != staged:
                    if not retry:
                        run.metadata["memory_feedback"] = copy.deepcopy(previous)
                    return
                if not _matches_delivery_event(committed, previous):
                    return
            enabled = agent_runtime_hooks_enabled()
            capture = memory_capture_enabled(ctx)
            queued = previous.get("memory_status") == "queued"
            if not enabled or not capture:
                reason = "memory_capture_disabled" if enabled else "memory_hooks_disabled"
                if retry or queued:
                    feedback = {**previous, "reason": reason}
                    for key in ("memory_status", "conversation_status"):
                        if feedback.get(key) in ("unavailable", "queued"):
                            feedback[key] = "skipped"
                    run.metadata["memory_feedback"] = feedback
                    run.add_event("runtime.memory_writeback", "终态记忆投递已停用", feedback)
                else:
                    run.add_event(
                        "runtime.memory_writeback",
                        "记忆采集已停用，未写入结果记忆" if enabled else "终态记忆回写未启用",
                        {"remembered": False, "status": str(run.status), "reason": reason},
                    )
                return
            task = committed.metadata.get("task_context")
            identity_fields = ("task_id", "root_run_id")
            task_valid = isinstance(task, dict) and all(
                isinstance(task.get(key), str) and task[key].strip() for key in identity_fields
            )
            current_task = run.metadata.get("task_context")
            if (
                not isinstance(task, dict)
                or not task_valid
                or not isinstance(current_task, dict)
                or any(current_task.get(key) != task[key] for key in identity_fields)
            ):
                run.add_event(
                    "runtime.memory_writeback",
                    "原任务身份未核对通过，未写入结果记忆",
                    {
                        "remembered": False,
                        "status": str(run.status),
                        "reason": "source_task_identity_unavailable"
                        if not task_valid
                        else "source_task_identity_changed",
                    },
                )
                return
            summary, metadata = self._memory_identity(committed, committed_report, ctx, task)
            if queued or "delivery_source_sha256" in previous:
                metadata["delivery_source_sha256"] = self._delivery_source(committed, ctx)
            if (retry or queued) and (
                previous != run.metadata.get("memory_feedback")
                or any(previous.get(key) != value for key, value in metadata.items())
            ):
                return
            try:
                metadata.update(recovery_learning_metadata(committed))
                # The ledger retains replaced steps and failed attempts. Only the
                # calls covered by this outcome's evidence belong in success memory.
                accepted_calls = {
                    (row["step_id"], row["call_id"])
                    for row in committed_report["steps"]
                    if row.get("accepted") is True
                    and isinstance(row.get("step_id"), str)
                    and isinstance(row.get("call_id"), str)
                }
                receipt = record_run_outcome(
                    user_id=committed.user_id,
                    task=committed.message,
                    context=ctx,
                    tool_calls=tuple(
                        (call.tool_id, call.action)
                        for call in committed.tool_calls
                        if not completed
                        or (
                            call.status == "completed"
                            and (call.step_id, call.call_id) in accepted_calls
                        )
                    ),
                    summary=summary,
                    success=completed,
                    session_id=str(ctx.get("session_id") or ctx.get("conversation_id") or ""),
                    metadata=metadata,
                )
            except _DELIVERY_ERRORS:
                # The acknowledgement can be lost after either store committed.
                # Reconcile these original idempotency keys under fresh authority.
                logger.warning("terminal memory acknowledgement unavailable", exc_info=True)
                receipt = {
                    "memory_status": "unavailable",
                    "conversation_status": "unavailable"
                    if ctx.get("session_id") or ctx.get("conversation_id")
                    else "skipped",
                    "remembered": False,
                    "reason": "terminal_delivery_unconfirmed",
                }
            feedback = {**metadata, **receipt}
            if (
                retry
                and receipt.get("reason")
                in {"conversation_write_unconfirmed", "terminal_delivery_unconfirmed"}
                and previous.get("memory_status") in {"pending", "active", "rejected", "withdrawn"}
            ):
                # Older deliveries could already have an independent memory acknowledgement.
                for key in ("memory_status", "memory_id", "remembered"):
                    if key in previous:
                        feedback[key] = previous[key]
            if (
                retry
                and previous.get("conversation_status") == "written"
                and feedback["conversation_status"] in {"skipped", "unavailable"}
            ):
                feedback["conversation_status"] = "written"
            if run.metadata.get("memory_feedback") == feedback:
                return
            run.metadata["memory_feedback"] = feedback
            run.add_event(
                "runtime.memory_writeback",
                "已记录终态记忆处理结果",
                feedback,
            )
        except _DELIVERY_ERRORS:
            logger.warning("terminal memory source verification unavailable", exc_info=True)
            if not retry:
                # Without a verified source and delivery scope, this is diagnostic
                # only. Never give the sweeper authority to backfill this run.
                run.add_event(
                    "runtime.memory_writeback.source_unavailable",
                    "原始终态证据暂不可核对，未投递记忆",
                    {
                        "remembered": False,
                        "status": str(run.status),
                        "reason": "terminal_memory_source_unavailable",
                    },
                )

    def observe_complexity_outcome_for(self, run: AgentRun) -> dict[str, Any]:
        """Export a derived observation after commit; the run remains the fact source.

        The caller persists the feedback marker with its original run CAS. A
        lost export acknowledgement may repeat this observational log row; its
        stable sample_id permits deduplication and no training reward is emitted.
        """
        from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest

        if not run.metadata.get("task_complexity"):
            return {"status": "not_applicable"}
        try:
            committed = self.repository.get(run.run_id)
            projection = complexity_outcome_projection(committed) if committed else {}
            if (
                committed is None
                or canonical_digest(committed.final_output) != canonical_digest(run.final_output)
                or projection.get("status") != "observed"
                or projection != complexity_outcome_projection(run)
            ):
                return {"status": "blocked", "reason": "terminal_receipt_not_committed"}
            previous = run.metadata.get("task_complexity_feedback") or {}
            if (
                previous.get("sample_id") == projection["sample_id"]
                and previous.get("exported") is True
            ):
                return previous
            from app.neuro_bus.routing.routing_log import append_routing_decision

            append_routing_decision(
                trace_id=projection["sample_id"],
                features=[],
                action="conscious",
                latency_ms=0.0,
                outcome="complexity_observed",
                reward=None,
                sla_hit=None,
                success=None,
                extra={"source": "task_complexity", "training_eligible": False, **projection},
            )
            feedback = {**projection, "exported": True}
            run.metadata["task_complexity_feedback"] = feedback
            run.add_event(
                "runtime.complexity.feedback",
                "原复杂度决策已关联独立核验结果",
                {
                    "sample_id": projection["sample_id"],
                    "evidence_digest": canonical_digest(projection),
                },
            )
            return feedback
        except _DELIVERY_ERRORS:
            logger.debug("complexity observation export unavailable", exc_info=True)
            return {"status": "blocked", "reason": "observation_export_unavailable"}

    def _propose_recovery_learning(self, run: AgentRun) -> None:
        """Observe original evidence and queue the existing NeuroBus proposal."""
        from app.application.agent_orchestrator.recovery_learning import (
            observe_recovery_learning,
        )
        from app.application.agent_orchestrator.redecomposition import (
            RedecompositionBlocked,
            recovery_learning_candidate,
        )
        from app.application.agent_orchestrator.worker_repository import ClaimedRunRepository

        try:
            committed = self.repository.get(run.run_id)
            if committed is None or committed.user_id != run.user_id:
                raise RedecompositionBlocked(
                    "recovery_source_uncommitted", "恢复来源不属于原 SQL 任务"
                )
            # A claimed worker may save only its own run. Cross-task advice is
            # reconciled by the existing dispatcher after it settles this claim.
            if not isinstance(self.repository, ClaimedRunRepository):
                observe_recovery_learning(self.repository, committed)
            committed = self.repository.get(run.run_id)
            if committed is None:
                return
            # The observer's original SQL CAS may have appended qualification or
            # withdrawal. A later memory save must preserve that durable winner.
            run.metadata["recovery_learning"] = {
                **copy.deepcopy(run.metadata.get("recovery_learning") or {}),
                **copy.deepcopy(committed.metadata.get("recovery_learning") or {}),
            }
            committed_ids = {event.event_id for event in committed.events}
            run.events = [
                *copy.deepcopy(committed.events),
                *(event for event in run.events if event.event_id not in committed_ids),
            ]
            candidate = recovery_learning_candidate(committed)
        except RedecompositionBlocked as exc:
            run.metadata["recovery_learning"] = {
                **copy.deepcopy(run.metadata.get("recovery_learning") or {}),
                "acceptance": "BLOCKED",
                "blocked_reason": exc.code,
                "automatically_applied": False,
            }
            return
        if not candidate:
            return
        previous = run.metadata.get("recovery_learning") or {}
        if previous.get("candidate_id") == candidate["candidate_id"] and previous.get("queued"):
            return
        from app.mod_sdk.neuro_bus_runtime import publish_neuro_event_runtime

        try:
            queued = publish_neuro_event_runtime(
                "evolution.reflect",
                {
                    "action": "propose",
                    "target": "prompt_template",
                    "critique": "原 SQL 局部恢复结果需要独立留出复验，尚未证明策略改进",
                    "proposal": candidate,
                    "evidence": candidate["source"],
                },
                "ai_service",
            )
        except RECOVERABLE_ERRORS:
            queued = False
            logger.debug("recovery candidate observation remains pending", exc_info=True)
        # A queue ACK proves candidate intake only; never training or promotion.
        run.metadata["recovery_learning"] = {
            **copy.deepcopy(run.metadata.get("recovery_learning") or {}),
            **candidate,
            "queued": bool(queued),
            "delivery_status": "queued" if queued else "neurobus_unavailable",
        }

    @staticmethod
    def run_outcome_summary(run: AgentRun) -> str:
        """终态摘要：优先取工具输出的可读字段，退化为错误/状态描述。"""
        outputs = (
            run.final_output.get("node_outputs") if isinstance(run.final_output, dict) else None
        )
        if isinstance(outputs, dict):
            for value in outputs.values():
                if isinstance(value, dict):
                    for key in ("summary", "message", "output", "result", "preview"):
                        text = str(value.get(key) or "").strip()
                        if text:
                            return text[:600]
                elif isinstance(value, str) and value.strip():
                    return value.strip()[:600]
        return str(run.error or run.status or "")[:600]
