"""Bounded repair policy for replay-safe steps, using explicit storage and accounting."""

from __future__ import annotations

import copy
import math
import time
from datetime import UTC, datetime
from threading import Event
from typing import Any

from app.application.agent_orchestrator.run_lifecycle import requires_retry_reconciliation
from app.application.agent_orchestrator.run_models import AgentRun, AgentStep
from app.application.agent_orchestrator.run_repository import AgentRunRepository
from app.application.agent_orchestrator.run_usage import RunUsageLedger
from app.application.agent_orchestrator.runtime_dependencies import RuntimeDependencies
from app.domain.task_lifecycle.failure_protocol import recovery_decision
from app.domain.task_lifecycle.machine import DEFAULT_MAX_ATTEMPTS
from app.infrastructure.auth.agent_mod_scope import primary_admin
from app.utils.operational_errors import RECOVERABLE_ERRORS


def _live_full_mode_authorized(context: dict[str, Any], step: AgentStep) -> bool:
    """Check live owner or local administrator authority for this step. A mode preference grants no authority."""
    from sqlalchemy import select
    from sqlalchemy.exc import SQLAlchemyError

    from app.db.models import Tenant
    from app.db.session import get_host_db
    from app.infrastructure.auth.agent_mod_scope import AgentModAuthorizationError, _bound_actor

    if "_credential_authorization" in context or not context.get("_actor_authorization"):
        return False
    try:
        with get_host_db() as db:
            actor = _bound_actor(context, session=db)
            binding = context["_actor_authorization"]
            market = binding["market_authorization"]
            if market.get("is_admin"):
                from app.application.desktop_consent import permits_admin_action

                if step.tool_id != "desktop_automation":
                    return primary_admin(context)
                if step.action == "computer_observe" and step.risk == "low":
                    return permits_admin_action(binding, step.action)
                return (
                    step.action == "computer_execute" and step.risk == "high"
                    and context.get("source") == "xiaox_runtime" and bool(context.get("parent_run_id"))
                    and step.params.get("target") == "desktop" and bool(step.params.get("snapshot_id"))
                    and permits_admin_action(binding, step.action, inputs=True)
                )
            if (
                actor.tier != "enterprise"
                or not actor.tenant_id
                or str(actor.tenant_id) != context.get("tenant_id")
                or market.get("account_kind") not in {"", "enterprise"}
                or market.get("impersonating_owner_id") is not None
            ):
                return False
            return (
                db.scalar(
                    select(Tenant.id).where(
                        Tenant.id == actor.tenant_id,
                        Tenant.owner_user_id == actor.id,
                        Tenant.is_active.is_(True),
                    )
                )
                is not None
            )
    except (AgentModAuthorizationError, SQLAlchemyError) + RECOVERABLE_ERRORS:
        return False


def _requires_frozen_parameters(
    run: AgentRun, runtime_context: dict[str, Any] | None, *, repository: Any = None
) -> bool:
    """Xiaox owns replanning; its child graph cannot mint a second model loop."""
    contexts = (run.metadata.get("runtime_context") or {}, runtime_context or {})
    if run.metadata.get("runtime_type") in {"codex", "xiaox"} or any(
        context.get("source") in {"codex_runtime", "xiaox_runtime"} for context in contexts
    ):
        return True
    parent_ids = {str(context.get("parent_run_id") or "") for context in contexts} - {""}
    if not parent_ids:
        return False
    try:
        if repository is None:
            from app.application.agent_orchestrator.run_repository import get_agent_run_repository

            repository = get_agent_run_repository()
        for parent_id in parent_ids:
            parent = repository.get(parent_id)
            if parent is None or parent.metadata.get("runtime_type") in {"codex", "xiaox"}:
                return True
    except RECOVERABLE_ERRORS:
        # Missing ancestry is never authority to change a persisted request.
        return True
    return False


_MAX_REPAIR_ATTEMPTS = 4


class RunRepair:
    def __init__(
        self,
        repository: AgentRunRepository,
        usage: RunUsageLedger,
        dependencies: RuntimeDependencies,
    ) -> None:
        self.repository = repository
        self.usage = usage
        self.dependencies = dependencies

    def prepare_repair_or_retry(
        self,
        run: AgentRun,
        step: AgentStep,
        *,
        runtime_context: dict[str, Any],
    ) -> bool:
        from app.domain.employee.trigger_binding import event_repair_limits

        tokens, steps, _ = event_repair_limits(run.metadata.get("runtime_context") or {})
        if tokens or steps:
            # Native execution owns these counters, including retries.
            return False
        if self.requires_reconciliation(run, step):
            return False
        if not self.can_auto_execute(step):
            return False
        sources = self.repair_sources(run, runtime_context)
        automatic = not any(
            self.repair_override_for_step(step, overrides) is not None for _, overrides in sources
        )
        if automatic:
            override = self._automatic_read_retry(run, step, runtime_context)
            if override is None:
                return False
            sources.append(("tool_spec.automatic_retry", {step.node_id: override}))
        previous = copy.deepcopy(run) if automatic else None
        for source_name, overrides in sources:
            override = self.repair_override_for_step(step, overrides)
            if override is None:
                continue
            limit = min(
                _MAX_REPAIR_ATTEMPTS,
                self.coerce_positive_int(override.get("max_attempts"))
                or step.max_repair_attempts
                or 1,
            )
            limit = self._limit_from_tool_spec(step, limit)
            if limit <= 0 or len(step.repair_history) >= limit:
                return False
            params_patch = self.params_patch_from_repair(override)
            retry_without_patch = bool(
                override.get("retry") or override.get("retry_without_param_change")
            )
            if not params_patch and (not retry_without_patch):
                return False
            previous_params = copy.deepcopy(step.params)
            candidate_params = copy.deepcopy(previous_params)
            if params_patch:
                candidate_params.update(copy.deepcopy(params_patch))
                if candidate_params != previous_params and _requires_frozen_parameters(
                    run, runtime_context, repository=self.repository
                ):
                    return False
                validation = self.dependencies.validate(step.tool_id, step.action, candidate_params)
                if not validation.ok:
                    run.add_event(
                        "step.repair_rejected",
                        "受控修复未通过 ToolSpec 校验",
                        {
                            "step_id": step.step_id,
                            "node_id": step.node_id,
                            "tool_id": step.tool_id,
                            "action": step.action,
                            "error_code": validation.error_code,
                            "message": validation.message,
                        },
                    )
                    return False
            if previous_params == candidate_params and (not retry_without_patch):
                return False
            step.params = candidate_params
            repair_record = {
                "attempt_count": step.attempt_count,
                "source": source_name,
                "error": step.error,
                "params_patch": params_patch,
                "previous_params": previous_params,
                "next_params": copy.deepcopy(step.params),
                "reason": str(override.get("reason") or override.get("message") or ""),
            }
            if automatic:
                repair_record["deadline_at"] = override["deadline_at"]
            step.repair_history.append(repair_record)
            step.status = "pending"
            step.output = {}
            step.error = ""
            run.status = "retrying"
            self.usage.refresh_repair_metadata(run)
            run.add_event(
                "step.repair_applied",
                f"步骤 {step.node_id} 已应用受控修复",
                {
                    "step_id": step.step_id,
                    "node_id": step.node_id,
                    "tool_id": step.tool_id,
                    "action": step.action,
                    "source": source_name,
                    "attempt_count": step.attempt_count,
                    "repair_count": len(step.repair_history),
                    "params_patch": params_patch,
                },
            )
            run.add_event(
                "step.retry_scheduled",
                f"步骤 {step.node_id} 将按修复参数重试",
                {
                    "step_id": step.step_id,
                    "node_id": step.node_id,
                    "tool_id": step.tool_id,
                    "action": step.action,
                    "attempt_count": step.attempt_count + 1,
                    "max_repair_attempts": limit,
                },
            )
            if previous is not None:
                if not self.repository.save_if_unchanged(run, previous):
                    from app.application.agent_orchestrator.worker_repository import WorkerLeaseLost

                    current = self.repository.get(run.run_id) or previous
                    run.__dict__.update(copy.deepcopy(current.__dict__))
                    raise WorkerLeaseLost("original read changed before automatic retry checkpoint")
            else:
                self.repository.save(run)
            return True
        return False

    def _automatic_read_retry(
        self, run: AgentRun, step: AgentStep, context: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Discover safe defaults from the original ToolSpec and persisted call.

        The same repair owner keeps its SQL counters and immutable parameters.
        Delay consumes the original first call's time allowance, never a fresh
        restart window, and no database transaction is held while waiting.
        """
        from app.application.agent_orchestrator.business_write_guard import recheck_worker_claim
        from app.application.agent_orchestrator.tool_permission import actor_tool_denial
        from app.application.tool_execution_deadline import remaining_invocation_seconds
        from app.domain.task_lifecycle.budget import budget_exceeded_payload
        from app.infrastructure.chat_stream_lifetime import current_lifetime
        from app.infrastructure.llm.retry_policy import retry_delay

        spec = self.dependencies.action_spec(step.tool_id, step.action)
        error_code = str(step.output.get("error_code") or "")
        pre_dispatch_retryable = error_code in {
            "tool_rate_limited",
            "tool_concurrency_limited",
            "tool_admission_timeout",
        } and step.output.get("execution_status") == "not_started"
        transient_retryable = (
            step.output.get("failure_category") == "transient"
            and error_code
            in {
                "tool_unavailable",
                "tool_rate_limited",
                "tool_concurrency_limited",
                "tool_admission_timeout",
            }
        )
        if (
            spec is None
            or run.status not in {"running", "retrying"}
            or step.status != "failed"
            or not spec.read_only
            or not spec.idempotent
            or spec.risk != "low"
            or step.output.get("retryable") is not True
            or not (transient_retryable or pre_dispatch_retryable)
            or step.attempt_count >= DEFAULT_MAX_ATTEMPTS
            or self._limit_from_tool_spec(step, DEFAULT_MAX_ATTEMPTS - 1) <= 0
        ):
            return None
        calls = [call for call in run.tool_calls if call.step_id == step.step_id]
        if not calls or calls[-1].output != step.output or calls[-1].params != step.params:
            return None
        try:
            started = datetime.fromisoformat(calls[0].started_at.replace("Z", "+00:00"))
            if started.tzinfo is None:
                started = started.replace(tzinfo=UTC)
            deadline = started.timestamp() + float(calls[0].metadata["timeout_seconds"])
            for key in ("xiaox_runtime", "codex_runtime"):
                runtime = run.metadata.get(key) or {}
                value = runtime.get("execution_deadline_at", runtime.get("deadline_at"))
                if value is not None:
                    if not math.isfinite(float(value)):
                        return None
                    deadline = min(deadline, float(value))
        except (TypeError, ValueError, KeyError, OverflowError):
            return None
        retry_after_raw = (
            step.output.get("retry_after_seconds")
            if step.output.get("retry_after_seconds") is not None
            else step.output.get("retry_after")
        )
        delay = retry_delay(step.attempt_count, str(retry_after_raw or ""))
        if delay > 5.0:
            # A long provider cooldown belongs to the existing queue/dependency
            # owner, never a shortened Retry-After or a blocked tool worker.
            return None

        def permitted() -> bool:
            command = self.repository.latest_task_control(run.run_id)
            return (
                math.isfinite(deadline)
                and time.time() + delay < deadline
                and remaining_invocation_seconds(delay + 0.001) > delay
                and not (
                    command
                    and command.status == "requested"
                    and command.action in {"pause", "cancel"}
                )
                and budget_exceeded_payload(run, additional_cost_units=spec.cost_units) is None
                and actor_tool_denial(step.tool_id, step.action, context, step.params) is None
            )

        if not permitted():
            return None
        recheck_worker_claim()
        original = self.repository.get(run.run_id)
        if original is None:
            return None
        self._require_original_read(run, original)
        lifetime = current_lifetime.get()
        stopped = lifetime.stopped if lifetime is not None else Event()
        if stopped.wait(delay):
            return None
        delay = 0.0
        recheck_worker_claim()
        current = self.repository.get(run.run_id)
        if current is None:
            return None
        self._require_original_read(run, current)
        if not permitted():
            return None
        return {
            "retry": True,
            "max_attempts": DEFAULT_MAX_ATTEMPTS - 1,
            "deadline_at": deadline,
            "reason": "registered transient read; original call and budget retained",
        }

    @staticmethod
    def _require_original_read(run: AgentRun, current: AgentRun) -> None:
        if current.to_dict() != run.to_dict():
            from app.application.agent_orchestrator.worker_repository import WorkerLeaseLost

            run.__dict__.update(copy.deepcopy(current.__dict__))
            raise WorkerLeaseLost("original read changed during automatic retry backoff")

    @staticmethod
    def requires_reconciliation(run: AgentRun, step: AgentStep) -> bool:
        output = step.output or {}
        return bool(
            requires_retry_reconciliation(run)
            or output.get("retryable") is False
            or recovery_decision(output)["recovery_action"] not in {"retry", "repair"}
        )

    @staticmethod
    def coerce_positive_int(value: Any) -> int:
        try:
            parsed = int(value or 0)
        except (TypeError, ValueError):
            return 0
        return max(parsed, 0)

    def _limit_from_tool_spec(self, step: AgentStep, limit: int) -> int:
        """Cap existing repair ownership; never create another retry loop/counter."""
        if limit <= 0 or len(step.repair_history) >= limit:
            return 0
        spec = self.dependencies.action_spec(step.tool_id, step.action)
        if spec is None:
            return limit
        policy = spec.retry
        if not isinstance(policy, dict):
            return 0
        total = policy.get("max_attempts", 0)
        # Only the historical integer zero means unspecified. Malformed explicit
        # server policies fail closed, without coercing booleans or fractions.
        if type(total) is not int or total < 0:
            return 0
        if total == 0:
            return limit
        if step.attempt_count >= total:
            return 0
        return min(limit, total - 1)

    def apply_repair_policy(self, run: AgentRun, plan_metadata: dict[str, Any]) -> None:
        repair_policy = plan_metadata.get("repair_policy")
        repair_policy = repair_policy if isinstance(repair_policy, dict) else {}
        global_limit = self.coerce_positive_int(
            repair_policy.get("max_attempts") or plan_metadata.get("max_repair_attempts")
        )
        overrides = plan_metadata.get("repair_overrides")
        overrides = overrides if isinstance(overrides, dict) else {}
        for step in run.steps:
            node_policy = repair_policy.get(step.node_id)
            node_policy = node_policy if isinstance(node_policy, dict) else {}
            node_limit = self.coerce_positive_int(node_policy.get("max_attempts"))
            has_override = self.repair_override_for_step(step, overrides) is not None
            step.max_repair_attempts = self._limit_from_tool_spec(
                step,
                min(
                    _MAX_REPAIR_ATTEMPTS,
                    node_limit or global_limit or (1 if has_override else 0),
                ),
            )

    @staticmethod
    def repair_override_for_step(
        step: AgentStep, overrides: dict[str, Any]
    ) -> dict[str, Any] | None:
        keys = (step.node_id, f"{step.tool_id}.{step.action}", step.tool_id)
        for key in keys:
            candidate = overrides.get(key)
            if isinstance(candidate, dict):
                return candidate
        return None

    def repair_sources(
        self, run: AgentRun, runtime_context: dict[str, Any]
    ) -> list[tuple[str, dict[str, Any]]]:
        plan_meta = dict((run.metadata.get("plan") or {}).get("metadata") or {})
        sources: list[tuple[str, dict[str, Any]]] = []
        for source_name, container in (
            ("plan.metadata", plan_meta),
            ("runtime_context", dict(runtime_context or {})),
        ):
            for key in ("repair_overrides", "agent_repair_overrides"):
                overrides = container.get(key)
                if isinstance(overrides, dict):
                    sources.append((f"{source_name}.{key}", overrides))
        return sources

    @staticmethod
    def params_patch_from_repair(override: dict[str, Any]) -> dict[str, Any]:
        for key in ("params", "set_params", "patch_params"):
            candidate = override.get(key)
            if isinstance(candidate, dict):
                return dict(candidate)
        return {}

    @staticmethod
    def auto_execution_decision(
        step: AgentStep,
        runtime_context: dict[str, Any] | None = None,
        *,
        waiting_continuation: bool = False,
        preview: bool = False,
    ) -> dict[str, Any] | None:
        """Return the autonomy decision that authorizes this step without a new human click.

        The strict step contract still governs by default. Only the user's
        auto-approval mode may consult the shared autonomy policy, so hard
        boundaries, unregistered actions and vetoes keep blocking.
        """
        from app.application.agent_orchestrator.verification_development import development_action

        if (step.tool_id, step.action) == ("super_employee", "develop"):
            return None  # Repository execution binds a human decision to this workspace and task.
        if (step.tool_id, step.action) == ("employee", "execute") and development_action(
            step.params
        )[1] in {"write_file", "run_pytest"}:
            return None
        context = runtime_context if isinstance(runtime_context, dict) else {}
        from app.domain.employee.trigger_binding import event_repair_limits

        if (step.tool_id, step.action) == ("employee", "execute") and event_repair_limits(context)[
            2
        ]:
            return None
        if (
            not waiting_continuation
            and str(step.risk or "").lower() == "low"
            and bool(step.idempotent)
        ):
            return {"decision": "allow", "reason": "low-risk idempotent step", "risk": "low"}
        approval_mode = str(context.get("chat_approval_mode") or "").strip()
        if approval_mode not in {"auto", "full"}:
            return None
        if approval_mode == "full" and not _live_full_mode_authorized(context, step):
            return None
        from app.domain.autonomy.autonomy_guard import get_autonomy_guard
        from app.domain.autonomy.risk_types import (
            ProhibitedActionError,
            RiskLevel,
            parse_risk_level,
        )

        guard = get_autonomy_guard()
        session_input = (step.tool_id, step.action) == ("desktop_automation", "computer_execute")
        if session_input and (
            approval_mode != "full"
            or context["_actor_authorization"]["market_authorization"].get("is_admin") is not True
        ):
            return None
        if waiting_continuation:
            spec = guard.get_action_spec(step.tool_id, step.action)
            if (
                approval_mode != "full"
                or spec is None
                or spec.get("approval") in {"always", "interactive"}
                or str(step.risk).lower() not in {"low", "medium"}
            ):
                return None
        override = approval_mode == "full" and step.tool_id != "desktop_automation" and primary_admin(context)
        scope = "desktop_session" if session_input else "primary_admin" if override else None
        evaluate = guard.preview if preview else guard.evaluate
        try:
            decision = evaluate(
                {
                    "action": f"{step.tool_id}.{step.action}" if step.tool_id else step.action,
                    "tool_id": step.tool_id,
                    "operation": step.action,
                },
                context,
                action_id=f"auto_approval:{step.step_id}",
                source="agent_orchestrator.chat_auto_approval",
                **({"session_scope": scope} if scope else {}),
            )
        except ProhibitedActionError:
            return None
        if session_input and decision.decision != "auto_approve":
            return None
        if decision.decision == "blocked" or not decision.allowed or decision.requires_confirmation:
            return None
        if waiting_continuation and (
            decision.decision not in {"allow", "auto_approve"}
            or decision.risk_level not in {RiskLevel.LOW, RiskLevel.MEDIUM}
        ):
            return None
        rank = {
            RiskLevel.LOW: 0,
            RiskLevel.MEDIUM: 1,
            RiskLevel.HIGH: 2,
            RiskLevel.BLOCKED: 3,
        }
        declared = parse_risk_level(step.risk, default=RiskLevel.MEDIUM)
        if rank[decision.risk_level] < rank[declared]:
            # 登记风险低于步骤声明风险时保持等待，避免自动审批降低门槛。
            return None
        return {
            "decision": "auto_approved",
            "reason": (
                "chat_approval_mode=full: 主管理员在当前授权范围内自动审批"
                if override else "chat_approval_mode=full: 当前会话已授权，按共享自治策略自动审批"
                if approval_mode == "full"
                else "chat_approval_mode=auto: 用户已对本轮开启自动审批"
            ),
            "risk": decision.risk_level.value,
        }

    @staticmethod
    def can_auto_execute(step: AgentStep, runtime_context: dict[str, Any] | None = None) -> bool:
        return RunRepair.auto_execution_decision(step, runtime_context) is not None
