from __future__ import annotations

import copy
import json
from typing import TYPE_CHECKING, Any, cast

from app.application.agent_orchestrator.execution_lease import DurableExecutionLeaseMixin
from app.application.agent_orchestrator.run_models import (
    AgentRun,
    AgentStep,
    RunStatus,
    utc_now_iso,
)
from app.application.agent_orchestrator.runtime_context import merge_runtime_context
from app.domain.task_lifecycle.adapters import AGENT_TERMINAL_STATES, legacy_transition_allowed
from app.domain.task_lifecycle.failure_protocol import recovery_decision
from app.domain.task_lifecycle.results import (
    execution_result_error,
    execution_result_requires_reconciliation,
)

_CANCEL_PROPAGATION_KEY = "cancel_propagation"
_CANCEL_PROPAGATION_BATCH = 64
_CANCEL_PROPAGATION_DEPTH = 64


def reconcile_cancelled_subtasks(
    *, repository: Any, stopped: Any = None, cursor: dict[str, str] | None = None, limit: int = 16
) -> int:
    """Continue original SQL cancellation commands on the existing recovery worker."""
    import logging

    from sqlalchemy import JSON, and_, case, func, or_
    from sqlalchemy import cast as sql_cast
    from sqlalchemy.orm import aliased
    from sqlalchemy.sql.elements import ColumnElement

    from app.application.agent_orchestrator.orchestrator import AgentOrchestrator
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.db.models.agent import AgentRunRecord
    from app.db.models.agent import AgentTaskCommandRecord as Command
    from app.utils.operational_errors import RECOVERABLE_ERRORS

    if not isinstance(repository, SQLAlchemyAgentRunRepository):
        return 0
    cursor = cursor if cursor is not None else {}
    with repository.transaction(read_only=True) as db:
        column = Command.metadata_json
        dialect = db.get_bind().dialect.name
        payload: ColumnElement[Any]
        if dialect == "sqlite":
            payload = case((func.json_valid(column) == 1, column), else_="{}")
            state = func.json_extract(payload, f"$.{_CANCEL_PROPAGATION_KEY}.state")
        elif dialect == "postgresql":
            payload = sql_cast(
                case((func.pg_input_is_valid(column, "jsonb"), column), else_="{}"), JSON
            )
            state = func.json_extract_path_text(payload, _CANCEL_PROPAGATION_KEY, "state")
        else:
            return 0
        newer = aliased(Command)
        query = (
            db.query(Command)
            .join(AgentRunRecord, AgentRunRecord.run_id == Command.run_id)
            .filter(
                Command.action == "cancel",
                Command.status.in_(("requested", "applied")),
                func.coalesce(state, "") != "complete",
            )
        )
        newer_than_command = or_(
            newer.created_at > Command.created_at,
            and_(
                newer.created_at == Command.created_at,
                newer.command_id > Command.command_id,
            ),
        )
        newer_any = (
            db.query(newer.command_id)
            .filter(newer.run_id == Command.run_id, newer_than_command)
            .exists()
        )
        newer_cancel = (
            db.query(newer.command_id)
            .filter(
                newer.run_id == Command.run_id,
                newer.action == "cancel",
                newer.status.in_(("requested", "applied")),
                newer_than_command,
            )
            .exists()
        )
        query = query.filter(
            case(
                (AgentRunRecord.status == "cancelled", ~newer_cancel),
                else_=~newer_any,
            )
        )
        if cursor.get("created_at") and cursor.get("command_id"):
            query = query.filter(
                or_(
                    Command.created_at > cursor["created_at"],
                    and_(
                        Command.created_at == cursor["created_at"],
                        Command.command_id > cursor["command_id"],
                    ),
                )
            )
        rows = (
            query.order_by(Command.created_at, Command.command_id)
            .limit(max(1, min(limit, 64)))
            .all()
        )
        commands = [
            (row.run_id, row.requested_by or "", row.created_at, row.command_id) for row in rows
        ]
    if not commands:
        cursor.clear()
        return 0
    service = AgentOrchestrator(repository=repository)
    handled = 0
    for run_id, actor, created_at, command_id in commands:
        if stopped is not None and stopped():
            break
        try:
            service._cancel_run_only(run_id, requested_by=actor, command_id=command_id)
            service._cancel_bound_children(run_id, requested_by=actor, command_id=command_id)
            handled += 1
        except RECOVERABLE_ERRORS:
            logging.getLogger(__name__).warning(
                "Original child cancellation remains pending run=%s", run_id, exc_info=True
            )
        cursor.update(created_at=created_at, command_id=command_id)
    return handled


def _compensation_blocks_continuation(run: AgentRun) -> bool:
    """Current access or a missing receipt cannot undo a past compensation fact."""
    history = run.metadata.get("compensation_results") or []
    failure = run.metadata.get("compensation_failure") or {}
    if not isinstance(history, list) or any(
        not isinstance(row, dict) or not isinstance(row.get("node_id"), str) for row in history
    ):
        return True
    if any(row.get("success") is True for row in history):
        return True
    if failure and (
        not isinstance(failure, dict)
        or recovery_decision(failure)["recovery_action"] in {"reconcile", "resume"}
    ):
        return True
    latest = {row["node_id"]: row for row in history}
    return any(
        not row.get("outcome")
        or recovery_decision(row)["recovery_action"] in {"reconcile", "resume"}
        for row in latest.values()
    )


def requires_retry_reconciliation(run: AgentRun, *, respect_retry_policy: bool = True) -> bool:
    from app.application.agent_orchestrator.result_verification import verification_blocked
    from app.application.agent_orchestrator.run_model_support import read_result_history

    recovery = run.metadata.get("recovery")
    return (
        read_result_history(run) is None
        or verification_blocked(run)
        or bool(run.metadata.get("compensated_node_ids"))
        or _compensation_blocks_continuation(run)
        or (respect_retry_policy and bool(run.metadata.get("non_retryable")))
        or (
            isinstance(recovery, dict) and recovery.get("state") == "manual_reconciliation_required"
        )
    )


def continuation_conversation_error(
    run: AgentRun,
    context: dict[str, Any],
    locked_db: Any = None,
    *,
    read_only: bool = False,
) -> str:
    """Never revive old history from a native checkpoint after clear/delete/rebinding."""
    conversation = str(context.get("conversation_id") or "").strip()
    session = str(context.get("session_id") or "").strip()
    if not (conversation or session):
        return ""
    if conversation and session and conversation != session:
        return "恢复任务的会话标识不一致，拒绝使用旧上下文"
    from app.application.workflow.workflow_types import plan_from_dict

    original = run.metadata.get("runtime_context")
    if original is None:
        original = {}
    elif not isinstance(original, dict):
        return "原任务冻结的会话范围无法读取，拒绝恢复旧上下文"
    plan = plan_from_dict(run.metadata.get("plan"))
    history_required = bool(
        (plan and any(node.tool_id == "conversation_history" for node in plan.nodes))
        or context.get("history")
        or original.get("history")
        or run.metadata.get("_xiaox_history")
    )
    task = run.metadata.get("task_context") or {}
    # Server-owned plan and request distinguish task workspaces from conversations.
    task_workspace = (
        plan is not None
        and plan.metadata.get("source") == "unified_task_api"
        and bool(run.metadata.get("task_request"))
        and bool(task.get("task_id"))
        and str(task["task_id"]) == str(context.get("workspace_id") or "")
    )
    # Employee context plans inherit their parent's task workspace alias. Its
    # synthetic conversation_id has no conversation/history revision of its own.
    if (
        not task_workspace
        and plan
        and run.plan_id.startswith("emp-collab-")
        and original.get("employee_collaboration_run") is True
        and original.get("parent_run_id")
        and conversation == context.get("workspace_id")
        and not session
        and not history_required
        and "_conversation_revision" not in context
        and all((node.tool_id, node.action) == ("employee", "context") for node in plan.nodes)
    ):
        from app.application.agent_orchestrator.run_repository import get_agent_run_repository
        from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run

        parent = get_agent_run_repository().get(str(original["parent_run_id"]))
        if (
            parent
            and parent.user_id == run.user_id
            and tenant_id_of_run(parent) == tenant_id_of_run(run)
            and mod_id_of_run(parent) == mod_id_of_run(run)
        ):
            parent_plan = plan_from_dict(parent.metadata.get("plan"))
            parent_task = parent.metadata.get("task_context") or {}
            parent_context = parent.metadata.get("runtime_context") or {}
            task_workspace = bool(
                parent_plan
                and parent_plan.metadata.get("source") == "unified_task_api"
                and parent.metadata.get("task_request")
                and conversation == parent_task.get("task_id") == parent_context.get("workspace_id")
                and not parent_context.get("session_id")
                and not parent_context.get("history")
                and "_conversation_revision" not in parent_context
            )
    if task_workspace and not (session or history_required or "_conversation_revision" in context):
        return ""
    from app.application.employee_runtime.scheduler_canonical import cron_task_correlation

    if (
        not history_required
        and "_conversation_revision" not in context
        and "_conversation_revision" not in (run.metadata.get("runtime_context") or {})
        and cron_task_correlation(run, context, plan)
    ):
        return ""
    if not (
        "_conversation_revision" in context
        or history_required
        or run.metadata.get("checkpoint")
        or run.metadata.get("recovery")
        or run.metadata.get("control")
        or any(step.status == "completed" for step in run.steps)
    ):
        return ""
    revision = context.get("_conversation_revision")
    if type(revision) is not int or revision < 0:
        return "恢复任务缺少原会话版本，不能使用旧上下文"
    original_session = str(original.get("session_id") or "")
    original_conversation = str(original.get("conversation_id") or "")
    if "_conversation_revision" in original and (original_session or original_conversation):
        from app.application.agent_orchestrator.run_models import RunContextScope

        incoming = RunContextScope(
            str(context.get("tenant_id")),
            str(context.get("mod_id") or context.get("active_mod_id") or ""),
            conversation or session,
            revision,
        )
        if (
            type(original["_conversation_revision"]) is not int
            or (
                original_session
                and original_conversation
                and original_session != original_conversation
            )
            or not incoming.matches(run)
        ):
            return "与原任务冻结的会话范围或版本不符，拒绝恢复旧上下文"
    from app.application.agent_orchestrator.business_write_guard import _same_database
    from app.application.task_conversation_store import durable_user_id
    from app.db.session import get_db
    from app.domain.shared_services.conversation_service import (
        begin_conversation_write,
        lock_conversation_session,
    )
    from app.http.request_context import reset_current_http_request, set_current_http_request
    from app.infrastructure.auth.agent_mod_scope import _bound_actor, agent_mod_execution_scope
    from app.request_active_mod_ctx import reset_request_active_mod_id, set_request_active_mod_id

    try:
        owner = durable_user_id(context.get("local_user_id") or context.get("actor_id"))
        identities = [context.get("local_user_id"), context.get("actor_id")]
        if str(run.user_id).isdigit():
            identities.append(run.user_id)
        if (
            owner is None
            or any(
                value not in (None, "") and durable_user_id(value) != owner for value in identities
            )
            or int(_bound_actor(context).id) != owner
        ):
            raise ValueError("conversation owner changed")
        # Restore the verified worker identity before opening the shared store.
        token = set_request_active_mod_id("")
        request_token = set_current_http_request(None)
        try:
            with agent_mod_execution_scope(context.get("_mod_authorization")), get_db() as db:
                if locked_db is not None and _same_database(locked_db.get_bind(), db.get_bind()):
                    db = locked_db
                elif not read_only:
                    begin_conversation_write(db)
                lock_conversation_session(
                    db,
                    session_id=conversation or session,
                    user_id=owner,
                    expected_revision=revision,
                    create=False,
                    **({"read_only": True} if read_only else {}),
                )
        finally:
            reset_current_http_request(request_token)
            reset_request_active_mod_id(token)
    except (PermissionError, ValueError):
        return "原会话已变更、删除或授权失效，拒绝恢复旧上下文"
    return ""


def can_replay_interrupted_read(step: AgentStep, spec: Any) -> bool:
    """Use the same current registry fence for startup and worker takeover."""
    return bool(
        step.idempotent
        and spec is not None
        and spec.idempotent
        and spec.read_only
        and step.risk == spec.risk == "low"
    )


def safe_continuation_error(
    run: AgentRun, *, approved_unsubmitted_step_id: str = "", elt_checkpoint_step_id: str = ""
) -> str:
    """Check persisted receipts and today's registry before any automatic replay."""
    from app.application.agent_orchestrator.tool_spec import get_tool_action_spec
    from app.application.agent_orchestrator.verification_integrity import (
        verified_execution_frontier,
    )
    from app.application.workflow.workflow_types import plan_from_dict, validate_plan_graph

    if run.metadata.get("compensated_node_ids"):
        return "原任务已有核验通过的补偿，不能复用已撤销的步骤；请按当前业务状态新建任务"
    if requires_retry_reconciliation(run):
        return "任务执行结果尚需人工核对，不能恢复执行"
    if str(run.metadata.get("trace_mode") or "").startswith("legacy_planner_run"):
        return "旧执行观察记录不能自动续跑，需要人工核对"
    plan = plan_from_dict(run.metadata.get("plan"))
    if plan is None or not plan.nodes or validate_plan_graph(plan) or plan.plan_id != run.plan_id:
        return "持久化计划缺失或无效，不能自动恢复"
    steps = {step.node_id: step for step in run.steps}
    if len(steps) != len(run.steps) or set(steps) != {node.node_id for node in plan.nodes}:
        return "计划与执行步骤不一致，不能恢复"
    approval_ids = plan.metadata.get("approval_required_node_ids") or []
    if not isinstance(approval_ids, list) or any(str(value) not in steps for value in approval_ids):
        return "持久化审批节点清单无效，不能恢复"
    verified_frontier = verified_execution_frontier(run)
    for node in plan.nodes:
        step = steps[node.node_id]
        from app.application.agent_orchestrator.result_verification import verified_step_output

        observed = verified_step_output(run, step) if step.status == "completed" else step.output
        if execution_result_requires_reconciliation(observed):
            return "步骤执行结果尚需人工核对，不能恢复执行"
        if (node.tool_id, node.action, node.params, node.depends_on) != (
            step.tool_id,
            step.action,
            step.params,
            step.depends_on,
        ):
            return "原计划与执行步骤已变化，不能恢复"
        if step.status == "completed":
            if observed.get("success") is not True or execution_result_error(observed):
                return "已完成步骤缺少成功回执，需要人工核对"
            continue
        if step.status == "skipped":
            continue
        spec = get_tool_action_spec(step.tool_id, step.action)
        if (
            verified_frontier
            and step.status == "pending"
            and spec is not None
            and node.risk == step.risk == spec.risk
            and node.idempotent == step.idempotent == spec.idempotent
        ):
            # Reenter the original graph to request this untouched node's own
            # approval. A verified predecessor grants no authority to its child;
            # prepare_safe_continuation clears the previous approved_step_id.
            continue
        if (
            step.risk == "high"
            and spec is not None
            and (
                (
                    approved_unsubmitted_step_id
                    and step.step_id == approved_unsubmitted_step_id
                    and step.status == "pending"
                )
                or (
                    elt_checkpoint_step_id
                    and step.step_id == elt_checkpoint_step_id
                    and step.status in {"running", "pending"}
                )
            )
        ):
            continue
        if (
            node.node_id in approval_ids
            or step.status not in {"pending", "running", "failed"}
            or not (
                node.idempotent
                and node.risk == step.risk
                and can_replay_interrupted_read(step, spec)
            )
        ):
            return "剩余步骤需要审批或结果核对，请通过原任务审批流程处理"
    return ""


def prepare_safe_continuation(
    run: AgentRun,
    *,
    requested_by: str,
    reason: str,
    approved_unsubmitted_step_id: str = "",
    elt_checkpoint_step_id: str = "",
) -> None:
    if error := safe_continuation_error(
        run,
        approved_unsubmitted_step_id=approved_unsubmitted_step_id,
        elt_checkpoint_step_id=elt_checkpoint_step_id,
    ):
        raise ValueError(error)
    for step in run.steps:
        if step.status in {"failed", "running"}:
            step.status, step.error, step.output = "pending", "", {}
    for call in run.tool_calls:
        if call.status == "running":
            call.status, call.error, call.finished_at = (
                "failed",
                "worker_lease_expired",
                utc_now_iso(),
            )
    run.status, run.error = "queued", ""
    approved_step_id = elt_checkpoint_step_id or approved_unsubmitted_step_id
    run.metadata["dispatch"] = {
        **(dict(run.metadata.get("dispatch") or {}) if approved_step_id else {}),
        "state": "queued",
        "approved_step_id": approved_step_id,
        "requested_by": requested_by,
        "queued_at": utc_now_iso(),
    }
    run.metadata["recovery"] = {"state": "safe_checkpoint_resume", "reason": reason}
    run.add_event(
        "run.continuation_queued",
        "保留已完成步骤，等待继续执行剩余安全步骤",
        {
            "requested_by": requested_by,
            "reason": reason,
            "completed_step_ids": [s.step_id for s in run.steps if s.status == "completed"],
        },
    )


def validate_safe_retry_update(run: AgentRun, previous: AgentRun) -> None:
    """Dedicated terminal-to-queued transition; ordinary saves remain monotonic."""
    if previous.status not in {"failed", "blocked"} or run.status != "queued":
        raise ValueError("任务状态不允许安全续跑")
    if error := safe_continuation_error(previous):
        raise ValueError(error)
    if error := safe_continuation_error(run):
        raise ValueError(error)
    if (run.run_id, run.user_id, run.created_at, run.metadata.get("plan")) != (
        previous.run_id,
        previous.user_id,
        previous.created_at,
        previous.metadata.get("plan"),
    ):
        raise ValueError("续跑不能更改原任务或计划")
    candidate = {s.step_id: s for s in run.steps}
    if set(candidate) != {s.step_id for s in previous.steps} or any(
        (s.node_id, s.tool_id, s.action, s.params, s.depends_on, s.risk, s.idempotent)
        != (
            candidate[s.step_id].node_id,
            candidate[s.step_id].tool_id,
            candidate[s.step_id].action,
            candidate[s.step_id].params,
            candidate[s.step_id].depends_on,
            candidate[s.step_id].risk,
            candidate[s.step_id].idempotent,
        )
        or (s.status in {"completed", "skipped"} and candidate[s.step_id].to_dict() != s.to_dict())
        for s in previous.steps
    ):
        raise ValueError("续跑不能重置已完成步骤的回执")


def resumed_run_status(run: AgentRun) -> RunStatus:
    saved = (run.metadata.get("control") or {}).get("resume_status")
    if saved in {"waiting_user", "waiting_approval", "waiting_input", "waiting_auth"}:
        return cast("RunStatus", saved)
    return "waiting_user" if any(step.status == "waiting_user" for step in run.steps) else "queued"


class RunLifecycleMixin(DurableExecutionLeaseMixin):
    """Cooperative pause, resume, and cancellation for an agent orchestrator."""

    if TYPE_CHECKING:
        execute_dispatched_run: Any

    _repo: Any

    def _persist_control(
        self, expected: AgentRun, control: str, *, requested_by: str, command_id: str
    ) -> AgentRun | None:
        """Rebase control changes on the latest same-generation audit snapshot."""
        import copy

        from app.application.agent_orchestrator.run_sql_repository import same_run_generation
        from app.application.agent_orchestrator.task_execution_models import (
            ExecutionControlConflict,
        )

        for _attempt in range(8):
            previous = self._repo.get(expected.run_id)
            if previous is None:
                return None
            if not same_run_generation(previous, expected):
                return cast("AgentRun", previous)
            command = self._repo.latest_task_control(expected.run_id)
            if (
                command is None
                or command.command_id != command_id
                or command.action != control
                or command.status not in {"requested", "applied"}
            ):
                return cast("AgentRun", previous)
            if previous.status in AGENT_TERMINAL_STATES or not legacy_transition_allowed(
                "agent", previous.status, "paused" if control == "pause" else "cancelled"
            ):
                return cast("AgentRun", previous)
            run = copy.deepcopy(previous)
            self._mark_controlled(run, control, requested_by=requested_by, command_id=command_id)
            if control == "pause":
                run.metadata["control"]["resume_status"] = (
                    previous.status
                    if previous.status
                    in {"waiting_user", "waiting_approval", "waiting_input", "waiting_auth"}
                    else "running"
                )
            try:
                saved = self._repo.save_control_if_unchanged(run, previous)
            except ExecutionControlConflict:
                if command.status == "requested":
                    self._repo.mark_task_control(command_id, "rejected", applied_at=utc_now_iso())
                raise
            if saved:
                stored = cast("AgentRun", self._repo.get(run.run_id))
                self._release_browser_run_resources(stored)
                return stored
        raise RuntimeError("agent run changed repeatedly while recording control")

    def pause_run(self, run_id: str, *, requested_by: str = "") -> AgentRun | None:
        run = self._repo.get(run_id)
        if run is None:
            return None
        if run.status == "paused":
            # A retained pre-upgrade pause may have committed before its queue projection.
            self._repo.save_control_if_unchanged(run, run)
            return cast("AgentRun | None", self._repo.get(run_id))
        if not legacy_transition_allowed("agent", run.status, "paused"):
            return cast("AgentRun | None", run)
        command = self._repo.request_task_control(run_id, "pause", requested_by=requested_by)
        execution = run.metadata.get("execution")
        execution_active = isinstance(execution, dict) and execution.get("state") == "active"
        if execution_active:
            run.metadata["control_request"] = {
                "action": "pause",
                "status": "requested",
                "requested_by": requested_by,
                "command_id": command.command_id,
            }
            return cast("AgentRun | None", run)
        stored = self._persist_control(
            run, "pause", requested_by=requested_by, command_id=command.command_id
        )
        if (
            stored is None
            or (stored.metadata.get("control") or {}).get("command_id") != command.command_id
        ):
            self._repo.mark_task_control(command.command_id, "rejected", applied_at=utc_now_iso())
        return cast("AgentRun | None", stored)

    def cancel_run(self, run_id: str, *, requested_by: str = "") -> AgentRun | None:
        result = self._cancel_run_only(run_id, requested_by=requested_by)
        command = self._repo.latest_task_control(run_id) if result is not None else None
        if result is not None and (
            result.status == "cancelled"
            or (
                command is not None
                and command.action == "cancel"
                and command.status in {"requested", "applied"}
            )
        ):
            self._cancel_bound_children(run_id, requested_by=requested_by)
        return result

    def _cancel_bound_children(
        self, run_id: str, *, requested_by: str, command_id: str = ""
    ) -> None:
        """Resume a bounded traversal from the original SQL command's cursor.

        The stack stores only link cursors, not another task state. Child controls
        commit before cursor advancement, so a crash may repeat a cancellation
        request but cannot skip an unvisited subtree or repeat business effects.
        """
        from app.application.agent_orchestrator.run_audit_scope import (
            _result_scope,
            bound_child_run_ids,
            contracted_child_identity,
        )
        from app.application.agent_orchestrator.run_sql_repository import (
            SQLAlchemyAgentRunRepository,
        )

        control_reader = getattr(
            self._repo, "latest_cancel_propagation_control", self._repo.latest_task_control
        )
        command = control_reader(run_id)
        if (
            command is None
            or command.action != "cancel"
            or command.status not in {"requested", "applied"}
            or command_id
            and command.command_id != command_id
        ):
            return
        progress = command.metadata.get(_CANCEL_PROPAGATION_KEY)
        if progress is None:
            stack = [{"run_id": run_id, "after": ""}]
        else:
            if (
                not isinstance(progress, dict)
                or progress.get("version") != 1
                or progress.get("state") not in {"pending", "complete"}
                or not isinstance(progress.get("stack"), list)
            ):
                raise ValueError("subtask_cancel_progress_invalid")
            stack = copy.deepcopy(progress["stack"])
            if (
                len(stack) > _CANCEL_PROPAGATION_DEPTH
                or any(
                    not isinstance(frame, dict)
                    or set(frame) != {"run_id", "after"}
                    or not isinstance(frame["run_id"], str)
                    or not frame["run_id"]
                    or not isinstance(frame["after"], str)
                    for frame in stack
                )
                or bool(stack) != (progress["state"] == "pending")
                or stack
                and stack[0]["run_id"] != run_id
            ):
                raise ValueError("subtask_cancel_progress_invalid")
            if not stack:
                return

        def bound(parent, child) -> bool:
            scope = _result_scope(parent) if parent is not None else None
            if (
                scope is None
                or child is None
                or scope != _result_scope(child)
                or child.run_id not in bound_child_run_ids(parent)
                or (child.metadata.get("runtime_context") or {}).get("parent_run_id")
                != parent.run_id
            ):
                return False
            if "subtask_contract" in child.metadata:
                try:
                    return (
                        contracted_child_identity(parent, child, check_goal=False).cancel_policy
                        == "propagate"
                    )
                except ValueError:
                    return False
            return True

        # Revalidate the saved path, including parents already visited before a
        # restart; a later scope/backlink change cannot borrow the old cursor.
        for index in range(1, len(stack)):
            if not bound(
                self._repo.get(stack[index - 1]["run_id"]), self._repo.get(stack[index]["run_id"])
            ):
                del stack[index:]
                break
        durable = isinstance(self._repo, SQLAlchemyAgentRunRepository)
        batch = _CANCEL_PROPAGATION_BATCH if durable else 4096
        for _ in range(batch):
            if not stack:
                break
            latest = control_reader(run_id)
            if (
                latest is None
                or latest.command_id != command.command_id
                or latest.status not in {"requested", "applied"}
            ):
                return
            frame = stack[-1]
            parent = self._repo.get(frame["run_id"])
            children = sorted(bound_child_run_ids(parent)) if parent is not None else []
            child_id = next((identity for identity in children if identity > frame["after"]), "")
            if not child_id:
                stack.pop()
                continue
            frame["after"] = child_id
            child = self._repo.get(child_id)
            if child_id in {item["run_id"] for item in stack} or not bound(parent, child):
                continue
            if len(stack) >= _CANCEL_PROPAGATION_DEPTH:
                raise ValueError("subtask_cancel_ancestry_limit; ancestor control remains active")
            self._cancel_run_only(child_id, requested_by=requested_by)
            stack.append({"run_id": child_id, "after": ""})
        if durable:
            self._save_cancel_progress(command, stack)
        elif stack:
            raise ValueError("subtask_cancel_traversal_limit; ancestor control remains active")

    def _save_cancel_progress(self, command: Any, stack: list[dict[str, str]]) -> bool:
        """CAS only original command metadata, under its existing run fence."""
        from app.db.models.agent import AgentRunRecord, AgentTaskCommandRecord

        with self._repo.transaction() as db:
            db.query(AgentRunRecord).filter_by(run_id=command.run_id).update(
                {AgentRunRecord.status: AgentRunRecord.status}, synchronize_session=False
            )
            run_record = db.get(AgentRunRecord, command.run_id)
            latest = (
                db.query(AgentTaskCommandRecord)
                .filter_by(run_id=command.run_id)
                .order_by(
                    AgentTaskCommandRecord.created_at.desc(),
                    AgentTaskCommandRecord.command_id.desc(),
                )
                .first()
            )
            if run_record is not None and run_record.status == "cancelled":
                latest = (
                    db.query(AgentTaskCommandRecord)
                    .filter_by(run_id=command.run_id, action="cancel")
                    .filter(AgentTaskCommandRecord.status.in_(("requested", "applied")))
                    .order_by(
                        AgentTaskCommandRecord.created_at.desc(),
                        AgentTaskCommandRecord.command_id.desc(),
                    )
                    .first()
                )
            if (
                latest is None
                or latest.command_id != command.command_id
                or latest.action != "cancel"
                or latest.status not in {"requested", "applied"}
                or json.loads(latest.metadata_json or "{}") != command.metadata
            ):
                return False
            metadata = copy.deepcopy(command.metadata)
            metadata[_CANCEL_PROPAGATION_KEY] = {
                "version": 1,
                "state": "pending" if stack else "complete",
                "stack": stack,
            }
            latest.metadata_json = json.dumps(metadata, ensure_ascii=False, sort_keys=True)
        return True

    def _cancel_run_only(
        self, run_id: str, *, requested_by: str = "", command_id: str = ""
    ) -> AgentRun | None:
        run = self._repo.get(run_id)
        if run is None:
            return None
        if run.status != "cancelled" and (
            run.status in AGENT_TERMINAL_STATES
            or not legacy_transition_allowed("agent", run.status, "cancelled")
        ):
            return cast("AgentRun | None", run)
        command = self._repo.latest_task_control(run_id)
        if command_id and (
            command is None
            or command.command_id != command_id
            or command.action != "cancel"
            or command.status not in {"requested", "applied"}
        ):
            return cast("AgentRun | None", run)
        if run.status == "cancelled":
            # A crash can leave the original run committed before its queue and command.
            self._cancel_queued_execution(run)
            if (
                command is not None
                and command.status == "requested"
                and command.action == "cancel"
                and (run.metadata.get("control") or {}).get("command_id") == command.command_id
            ):
                self._repo.mark_task_control(
                    command.command_id, "applied", applied_at=utc_now_iso()
                )
            return cast("AgentRun | None", run)
        if (
            command is None
            or command.action != "cancel"
            or command.status not in {"requested", "applied"}
        ):
            command = self._repo.request_task_control(run_id, "cancel", requested_by=requested_by)
        execution = run.metadata.get("execution")
        execution_active = isinstance(execution, dict) and execution.get("state") == "active"
        if execution_active:
            run.metadata["control_request"] = {
                "action": "cancel",
                "status": "requested",
                "requested_by": requested_by,
                "command_id": command.command_id,
            }
            return cast("AgentRun | None", run)
        stored = self._persist_control(
            run, "cancel", requested_by=requested_by, command_id=command.command_id
        )
        latest = self._repo.latest_task_control(run_id)
        if (
            latest is not None
            and latest.command_id == command.command_id
            and latest.status == "requested"
        ):
            self._repo.mark_task_control(
                command.command_id,
                "applied"
                if stored is not None
                and (stored.metadata.get("control") or {}).get("state") == "cancelled"
                else "rejected",
                applied_at=utc_now_iso(),
            )
        return cast("AgentRun | None", stored)

    def resume_run(
        self,
        run_id: str,
        *,
        requested_by: str = "",
        runtime_context: dict[str, Any] | None = None,
        execution_queue: Any = None,
        authenticated_binding: dict[str, Any] | None = None,
        authenticated_actor_binding: dict[str, Any] | None = None,
    ) -> AgentRun | None:
        run = self._repo.get(run_id)
        if run is None:
            return None
        if run.status != "paused":
            return cast("AgentRun | None", run)
        if requires_retry_reconciliation(run):
            raise ValueError("任务执行结果尚需人工核对，不能恢复执行")
        from app.application.agent_orchestrator.approval_grant import ApprovalGrantStorageError
        from app.application.agent_orchestrator.run_sql_repository import (
            SQLAlchemyAgentRunRepository,
        )
        from app.application.agent_orchestrator.task_execution_sql_repository import (
            SQLAlchemyTaskExecutionRepository,
        )

        if isinstance(self._repo, SQLAlchemyAgentRunRepository):
            from app.application.agent_orchestrator.resume_transaction import resume_and_enqueue

            if execution_queue is None:
                execution_queue = SQLAlchemyTaskExecutionRepository(
                    session_factory=self._repo._session_factory,
                    auto_create=self._repo.allows_schema_setup,
                )
            if not isinstance(execution_queue, SQLAlchemyTaskExecutionRepository):
                raise ApprovalGrantStorageError("持久化恢复需要持久化队列")
            return resume_and_enqueue(
                self._repo,
                execution_queue,
                run_id=run_id,
                principal_id=requested_by,
                runtime_context=runtime_context or {},
                authenticated_binding=authenticated_binding,
                authenticated_actor_binding=authenticated_actor_binding,
            )
        if execution_queue is not None:
            from app.application.agent_orchestrator.worker_repository import (
                TaskStorageMismatch,
                execution_queue_for_runs,
            )

            try:
                execution_queue = execution_queue_for_runs(
                    self._repo, execution_queue=execution_queue
                )
            except TaskStorageMismatch as exc:
                raise ApprovalGrantStorageError("内存恢复需要绑定原任务的执行队列") from exc
        from app.application.agent_orchestrator.session_renewal import renew_approval_session

        previous = copy.deepcopy(run)
        next_status = resumed_run_status(run)
        renew_approval_session(
            run,
            principal_id=requested_by,
            authenticated_binding=authenticated_binding,
            authenticated_actor_binding=authenticated_actor_binding,
            operation="resume",
        )
        context = merge_runtime_context(run, runtime_context)
        if execution_queue is not None:
            from app.application.agent_orchestrator.task_context import task_id_of_run
            from app.application.agent_orchestrator.task_models import TaskControlCommand

            command = TaskControlCommand(
                task_id=task_id_of_run(run),
                run_id=run_id,
                action="resume",
                requested_by=requested_by,
                status="applied",
                applied_at=utc_now_iso(),
            )
        else:
            command = self._repo.request_task_control(run_id, "resume", requested_by=requested_by)
        run.metadata["runtime_context"] = context
        run.metadata["control"] = {
            "state": "queued" if execution_queue is not None else "running",
            "requested_by": requested_by,
            "command_id": command.command_id,
        }
        run.status = next_status
        if execution_queue is not None and run.status == "queued":
            run.metadata["dispatch"] = {
                "state": "queued",
                "approved_step_id": "",
                "requested_by": requested_by,
                "queued_at": utc_now_iso(),
            }
        run.add_event(
            "run.resumed",
            "Agent run 已恢复",
            {"requested_by": requested_by, "command_id": command.command_id},
        )
        if execution_queue is not None:
            from app.application.agent_orchestrator.approval_grant import ApprovalGrantError
            from app.domain.task_lifecycle.adapters import LegacyTransitionError

            try:
                self._repo.save_if_unchanged(
                    run, previous, queue=execution_queue, resume_command=command
                )
            except LegacyTransitionError as exc:
                raise ApprovalGrantError(str(exc)) from exc
            return cast("AgentRun | None", self._repo.get(run_id))
        if not self._repo.save_if_unchanged(run, previous):
            self._repo.mark_task_control(command.command_id, "rejected", applied_at=utc_now_iso())
            return cast("AgentRun | None", self._repo.get(run_id))
        self._repo.mark_task_control(command.command_id, "applied", applied_at=utc_now_iso())
        if run.status != "queued":
            return cast("AgentRun | None", self._repo.get(run_id))
        self._execute_with_durable_lease(run, runtime_context=context)
        return cast("AgentRun | None", self._repo.get(run_id))

    def retry_run(
        self,
        run_id: str,
        *,
        requested_by: str = "",
        runtime_context: dict[str, Any] | None = None,
        auto_execute: bool = True,
        execution_queue: Any = None,
        authenticated_binding: dict[str, Any] | None = None,
        authenticated_actor_binding: dict[str, Any] | None = None,
    ) -> AgentRun | None:
        previous = self._repo.get(run_id)
        if previous is None:
            return None
        if requires_retry_reconciliation(previous):
            raise ValueError("任务执行结果尚需人工核对，不能恢复执行")
        if previous.status == "cancelled":
            raise ValueError("已取消任务不能自动重做，请明确发起新的业务任务")
        if previous.status not in {"failed", "blocked"}:
            return cast("AgentRun | None", previous)
        from app.application.agent_orchestrator.resume_transaction import retry_and_enqueue
        from app.application.agent_orchestrator.run_sql_repository import (
            SQLAlchemyAgentRunRepository,
        )

        if execution_queue is not None:
            from app.application.agent_orchestrator.worker_repository import (
                execution_queue_for_runs,
            )

            execution_queue = execution_queue_for_runs(self._repo, execution_queue=execution_queue)
        if isinstance(self._repo, SQLAlchemyAgentRunRepository):
            return retry_and_enqueue(
                self._repo,
                run_id=run_id,
                principal_id=requested_by,
                runtime_context=runtime_context or {},
                authenticated_binding=authenticated_binding,
                authenticated_actor_binding=authenticated_actor_binding,
            )
        run = copy.deepcopy(previous)
        from app.application.agent_orchestrator.session_renewal import renew_approval_session

        renew_approval_session(
            run,
            principal_id=requested_by,
            authenticated_binding=authenticated_binding,
            authenticated_actor_binding=authenticated_actor_binding,
            operation="retry",
        )
        run.metadata["runtime_context"] = merge_runtime_context(run, runtime_context)
        prepare_safe_continuation(run, requested_by=requested_by, reason="explicit_retry")
        if execution_queue is not None:
            saved = self._repo.save_retry_if_unchanged(run, previous, queue=execution_queue)
        else:
            saved = self._repo.save_retry_if_unchanged(run, previous)
        if not saved:
            raise ValueError("任务状态已变化，请刷新后重试")
        if auto_execute and execution_queue is None:
            return cast("AgentRun | None", self.execute_dispatched_run(run_id))
        return cast("AgentRun", self._repo.get(run_id))

    def _apply_requested_control(self, run: AgentRun) -> bool:
        command = self._repo.latest_task_control(run.run_id)
        if (
            command is None
            or command.status not in {"requested", "applied"}
            or command.action not in {"pause", "cancel"}
        ):
            return False
        target = "cancelled" if command.action == "cancel" else "paused"
        if (
            command.status == "applied"
            and run.status == target
            and (run.metadata.get("control") or {}).get("command_id") == command.command_id
        ):
            return True
        if command.status == "requested" and run.status not in AGENT_TERMINAL_STATES:
            # Preserve execution facts held only by this worker before rebasing
            # the control delta on the current same-generation snapshot.
            self._repo.save(run)
        # An already-applied command can outlive its old run projection. Rebase
        # only on the durable same-generation snapshot, not the worker's copy.
        stored = self._persist_control(
            run, command.action, requested_by=command.requested_by, command_id=command.command_id
        )
        if stored is None:
            return False
        import copy

        run.__dict__.update(copy.deepcopy(stored.__dict__))
        control = run.metadata.get("control") or {}
        applied = control.get("command_id") == command.command_id and run.status == (
            "cancelled" if command.action == "cancel" else "paused"
        )
        if command.status == "requested" and (not applied or command.action == "cancel"):
            self._repo.mark_task_control(
                command.command_id, "applied" if applied else "rejected", applied_at=utc_now_iso()
            )
        if applied and command.action == "cancel":
            self._cancel_bound_children(run.run_id, requested_by=command.requested_by)
        return True

    def _cancel_queued_execution(self, run: AgentRun) -> None:
        from app.application.agent_orchestrator.worker_repository import execution_queue_for_runs

        # The canonical queue transition preserves terminal receipts and open effects.
        queue = execution_queue_for_runs(self._repo)
        if queue is not None:
            queue.transition(run.run_id, "cancelled", error_code="cancelled", expected_run=run)

    @staticmethod
    def _mark_controlled(
        run: AgentRun,
        control: str,
        *,
        requested_by: str = "",
        command_id: str = "",
    ) -> None:
        channel = str(run.metadata.get("channel") or "").strip().lower()
        if (
            run.metadata.get("trace_mode")
            in {"legacy_planner_run", "legacy_planner_run_with_tools"}
            or channel in {"compat_chat_stream", "compat_chat_stream_langgraph"}
        ) and run.status in {"planning", "running", "retrying"}:
            # The observation callback may not have run yet. Persist the replay
            # gate atomically with control while the original stream can write.
            run.metadata["non_retryable"] = True
            run.metadata["recovery"] = {
                **(run.metadata.get("recovery") or {}),
                "state": "manual_reconciliation_required",
                "error_code": "legacy_stream_control_unsettled",
            }
        if (
            run.metadata.get("admin_employee_key")
            and run.metadata.get("non_retryable")
            and len(run.steps) == 1
            and run.steps[0].status == "running"
            and not run.final_output.get("admin_employee_receipt")
        ):
            # A pre-upgrade running step can have zero attempts even when its
            # non-idempotent callback already started. New grants transition pending to running.
            run.metadata["recovery"] = {
                **(run.metadata.get("recovery") or {}),
                "state": "manual_reconciliation_required",
                "error_code": "employee_call_in_flight",
            }
        if control == "cancel":
            for step in run.steps:
                if step.status in {"pending", "retrying", "waiting_user"}:
                    step.status = "skipped"
                    step.error = "run cancelled before execution"
            run.status = "cancelled"
            run.error = (
                "任务已停止继续执行；已有调用结果仍需人工核对"
                if requires_retry_reconciliation(run)
                else "run cancelled"
            )
            run.metadata["control"] = {
                "state": "cancelled",
                "requested_by": requested_by,
                "command_id": command_id,
            }
            run.final_output = {
                **dict(run.final_output or {}),
                "cancelled": True,
                "completed_step_ids": [
                    step.step_id for step in run.steps if step.status == "completed"
                ],
            }
            if not any(event.event_type == "run.cancelled" for event in run.events):
                run.add_event(
                    "run.cancelled",
                    "Agent run 已取消",
                    {
                        "requested_by": requested_by,
                        "execution_status": "cancelled",
                        "task_id": str(
                            (run.metadata.get("runtime_context") or {}).get("task_id") or run.run_id
                        ),
                        "tenant_id": str(
                            (run.metadata.get("runtime_context") or {}).get("tenant_id") or ""
                        ),
                        "trace_id": run.run_id,
                    },
                )
            return
        run.status = "paused"
        run.metadata["control"] = {
            "state": "paused",
            "requested_by": requested_by,
            "command_id": command_id,
        }
        if not any(event.event_type == "run.paused" for event in run.events):
            run.add_event("run.paused", "Agent run 已暂停", {"requested_by": requested_by})
