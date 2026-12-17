"""Bind authenticated product requests to the qualified local Xiaox runtime.

Requests supply neither credentials nor a provider. The host binds the original goal
without preplanning business actions; a Xiaox invocation never falls back into another engine.
"""

from __future__ import annotations

import asyncio
import copy
import logging
import os
from collections.abc import Callable
from typing import Any, Literal

from sqlalchemy.exc import TimeoutError as SQLAlchemyTimeoutError

from app.application.agent_orchestrator.run_lifecycle import continuation_conversation_error
from app.application.agent_orchestrator.run_models import AgentRun
from app.application.agent_orchestrator.run_repository import get_agent_run_repository
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.runtime_context import merge_runtime_context
from app.application.agent_orchestrator.task_context import apply_task_context
from app.application.agent_runtime import instructions as runtime_instructions
from app.application.agent_runtime.configuration import get_account_runtime_settings
from app.application.agent_runtime.goal_admission import (
    trusted_runtime_context as _trusted_context,
)
from app.application.agent_runtime.instructions import (
    frozen_developer_instructions as _frozen_developer_instructions,
)
from app.application.agent_runtime.instructions import goal_instructions as _goal_instructions
from app.application.agent_runtime.public_result import (
    _failure,
    public_runtime_result,
    request_persistence_uncertain,
)
from app.application.agent_runtime.runtime_error_surface import apply_setup_failure
from app.application.agent_runtime.verification_budget import (
    INTERACTIVE_BUDGET_KEY,
    interactive_query_budget,
)
from app.application.agent_runtime.xiaox_runtime import run_xiaox_agent
from app.application.agent_task_context import publish_admitted_chat_run
from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
from app.domain.task_lifecycle.agent_runtime_results import base_runtime_result
from app.domain.task_lifecycle.budget import apply_ai_budget_metadata, extract_ai_cost_budget_units
from app.domain.task_lifecycle.subtask_contract import SubtaskContractError
from app.infrastructure.auth.agent_mod_scope import AgentModAuthorizationError, _bound_actor
from app.infrastructure.llm.response_completion import required_model_capabilities
from app.infrastructure.xiaox.binding import (
    XiaoxBindingError,
    XiaoxBindingStore,
    validate_model_routes,
)
from app.infrastructure.xiaox.local_server import LocalRuntimeServer
from app.infrastructure.xiaox.policy import (
    RuntimePolicyError,
    RuntimeSettings,
    runtime_settings,
)
from app.infrastructure.xiaox.queued_runtime import (
    admit_runtime_request,
    record_runtime_request_result,
)
from app.infrastructure.xiaox.tools import XiaoxToolBridge
from app.node_role import passive_node_enabled
from app.utils.operational_errors import RECOVERABLE_ERRORS, operational_failure_category

logger = logging.getLogger(__name__)
_GATEWAY_OPERATIONAL_ERRORS = RECOVERABLE_ERRORS + (SQLAlchemyTimeoutError,)


def _log_gateway_failure(stage: str, error: Exception, *, run_id: str, admitted: bool) -> str:
    # Never log exception messages, SQL parameters, model credentials or user goals.
    kind = (
        "database_pool_timeout"
        if isinstance(error, SQLAlchemyTimeoutError)
        else operational_failure_category(error)
    )
    logger.warning(
        "Xiaox gateway failure stage=%s kind=%s error_type=%s admitted=%s run_id=%s",
        stage,
        kind,
        type(error).__name__,
        admitted,
        run_id,
    )
    return kind


_CONTEXT_COMPARISON = (
    "user_id", "actor_id", "tenant_id", "local_user_id", "mod_id", "active_mod_id",
    "_actor_authorization", "_credential_authorization", "_mod_authorization",
    "session_id", "conversation_id", "_conversation_revision", "workspace_id",
    "employee_id", "employee_tool_allowlist", "_employee_gate_contract", "_employee_event_binding", "workspace_root",
)
_EMPLOYEE_CONTEXT = frozenset({"employee_id", "employee_tool_allowlist", "_employee_gate_contract", "workspace_root"})


def _actions(value: list[str] | None) -> list[str] | None:
    if value is None:
        return None
    if not isinstance(value, list) or any(
        not isinstance(action, str) or not action.strip() or "." not in action for action in value
    ):
        raise XiaoxBindingError("invalid_allowed_actions", "员工工具授权列表无效")
    return sorted(set(value))


def _same_owner(
    run: AgentRun,
    incoming: dict[str, Any],
    owner: str,
    *,
    ancestor: bool = False,
) -> None:
    original = run.metadata.get("runtime_context") or {}
    if run.user_id != owner:
        raise XiaoxBindingError("owner_changed", "原任务不属于当前登录账号")
    # Actor seals must match as well as IDs. A different session cannot borrow
    # the authorization frozen into a previous worker's task.
    fields = tuple(
        key for key in _CONTEXT_COMPARISON if not ancestor or key not in _EMPLOYEE_CONTEXT
    )
    for key in fields:
        before, after = original.get(key), incoming.get(key)
        matches = (
            str(before) == str(after)
            if key in {"user_id", "tenant_id"}
            and type(before) in {str, int}
            and type(after) in {str, int}
            else before == after
        )
        if not matches:
            raise XiaoxBindingError("owner_changed", "原任务的身份、会话或员工范围已变化")
    merge_runtime_context(run, {key: incoming[key] for key in fields if key in incoming})
    _bound_actor(original)
    if "_credential_authorization" in original:
        from app.application.aiopen.service import api_key_execution_context_current

        try:
            credential_current = api_key_execution_context_current(original)
        except OSError as exc:
            raise XiaoxBindingError("owner_changed", "原调用凭据无法核验") from exc
        if not credential_current:
            raise XiaoxBindingError("owner_changed", "原调用凭据已撤销、过期或授权范围已变化")
    conversation = (
        {**original, "history": incoming["history"]} if incoming.get("history") else original
    )
    if error := continuation_conversation_error(run, conversation):
        raise XiaoxBindingError("conversation_changed", error)


def _duplicate_result(
    run: AgentRun, request: dict[str, Any], repository: SQLAlchemyAgentRunRepository
) -> dict[str, Any]:
    publish_admitted_chat_run(run.run_id, str(request.get("turn_id") or ""))
    if request.get("state") == "queued":
        from app.infrastructure.xiaox.queued_runtime import recover_interrupted_queue_request

        key = canonical_digest({"turn_id": request.get("turn_id"), "owner": run.user_id})
        if result := recover_interrupted_queue_request(repository, run, key):
            return {**public_runtime_result(result), "deduplicated": True}
    if isinstance(request.get("result"), dict):
        return {**public_runtime_result(request["result"]), "deduplicated": True}
    result = _failure(
        "runtime_request_in_progress", "原请求已受理，请读取原任务状态", run_id=run.run_id
    )
    result.update(execution_state=run.status, deduplicated=True, resume_required=True)
    return result


def _first_queue_claim(run, turn_id):
    queued = run.metadata.get("_xiaox_queued_request") or {}
    state = run.metadata.get("xiaox_runtime") or {}
    return (
        queued.get("state") == "queued" and queued.get("worker_turn_id") == turn_id
        and queued.get("generation") == state.get("generation") == 0
        and state.get("runtime_status") == "not_started" and not state.get("calls")
        and not state.get("runtime_config") and len(run.metadata.get("runtime_requests", {})) == 1
    )


async def run_runtime_task_async(
    *,
    task: str,
    system_prompt: str,
    runtime_context: dict[str, Any],
    history: list[dict[str, Any]] | None = None,
    input_data: dict[str, Any] | None = None,
    run_id: str | None = None,
    completion_mode: Literal["business", "reply", "auto"] = "business",
    allowed_actions: list[str] | None = None,
    gate: Callable[[str, str, dict[str, Any]], dict[str, Any]] | None = None,
    on_event: Callable[[dict[str, Any]], Any] | None = None,
    answer_to_waiting_input: bool = False,
    settings: RuntimeSettings | None = None,
    start_paused: bool = False,
    start_queued: bool = False,
    _repository: SQLAlchemyAgentRunRepository | None = None,
    _task_id: str | None = None,
    _management_dispatch: bool = False,
    _interactive_chat: bool = False,
) -> dict[str, Any]:
    """Create or explicitly resume a durable host-owned runtime parent."""
    resolved_id = str(run_id or "")
    if passive_node_enabled():
        return _failure("desktop_host_required", "请连接主运行电脑以执行或恢复任务", run_id=resolved_id)
    store = None
    request_key = ""
    admitted = False
    failure_stage = "runtime_admission"
    runtime_invoked = False
    try:
        if (
            not isinstance(task, str)
            or not task.strip()
            or not isinstance(system_prompt, str)
            or completion_mode not in {"business", "reply", "auto"}
            or type(answer_to_waiting_input) is not bool
            or type(start_paused) is not bool
            or type(start_queued) is not bool
            or type(_interactive_chat) is not bool
            or (start_paused and start_queued)
            or (start_paused and run_id)
            or (
                _task_id is not None
                and (
                    not isinstance(_task_id, str)
                    or not _task_id.strip()
                    or len(_task_id) > 160
                    or "/" in _task_id
                )
            )
        ):
            raise XiaoxBindingError("invalid_request", "任务或完成模式无效")
        context, owner = _trusted_context(runtime_context)
        from app.domain.task_lifecycle.execution_mode import (
            CONTEXT_KEY,
            METADATA_KEY,
            normalize_mode,
        )

        mode = normalize_mode(context.get(CONTEXT_KEY))
        actions = _actions(allowed_actions)
        employee_catalogue_bound = actions is not None
        failure_stage = "runtime_storage"
        repository = _repository or get_agent_run_repository()
        if not isinstance(repository, SQLAlchemyAgentRunRepository):
            raise XiaoxBindingError("durable_storage_required", "运行需要持久化任务仓储")
        store = XiaoxBindingStore(repository)
        parent = repository.get(resolved_id) if run_id else None
        previous = None
        if run_id:
            if parent is None:
                raise XiaoxBindingError("binding_missing", "原运行任务不存在")
            _same_owner(parent, context, owner)
            for prefix, alternate in (("run_codex_", "run_xiaox_"), ("run_xiaox_", "run_codex_")):
                if (
                    resolved_id.startswith(prefix)
                    and repository.get(alternate + resolved_id[len(prefix) :]) is not None
                ):
                    raise XiaoxBindingError(
                        "runtime_identity_conflict",
                        "同一请求存在两套任务记录，须核对原始回执，禁止重复执行",
                    )
            if parent.intent != "xiaox.runtime" or parent.metadata.get("runtime_type") != "xiaox":
                raise XiaoxBindingError("runtime_changed", "不能把其他引擎的任务恢复为 Xiaox")
            previous = parent.metadata.get("runtime_route") or (
                parent.metadata.get("xiaox_runtime") or {}
            ).get("runtime_config")
        ancestor = None
        parent_run_id = str(context.get("parent_run_id") or "")
        if not run_id and parent_run_id:
            ancestor = repository.get(parent_run_id)
            if ancestor is None:
                raise XiaoxBindingError("parent_missing", "员工父任务不存在")
            _same_owner(ancestor, context, owner, ancestor=True)
        from app.domain.employee.trigger_binding import event_repair_limits

        patch_tokens, patch_steps, _escalate = event_repair_limits(context)
        if (patch_tokens or patch_steps) and not run_id:
            # One event owns one native loop. Delegating into another loop would
            # replenish the original durable model/tool counters.
            if (
                ancestor is None
                or (ancestor.metadata.get("runtime_context") or {}).get("source")
                != "employee_trigger"
                or len(ancestor.steps) != 1
                or (ancestor.steps[0].tool_id, ancestor.steps[0].action)
                != ("employee", "execute")
            ):
                raise XiaoxBindingError(
                    "employee_patch_budget_scope", "专项修复预算不允许启动独立子执行循环"
                )
        from app.infrastructure.xiaox.hierarchy_tools import (
            narrow_hierarchy_actions,
            scoped_hierarchy_data,
        )

        authority_context = (
            (parent.metadata.get("runtime_context") or {}) if run_id and parent else context
        )
        if run_id and parent is not None and actions is None:
            actions = copy.deepcopy(parent.metadata.get("runtime_allowed_actions"))
        actions, gate, context_keys = narrow_hierarchy_actions(
            authority_context, actions, gate, repository=repository
        )
        context = scoped_hierarchy_data(context, context_keys) or {}
        input_data = scoped_hierarchy_data(input_data, context_keys)
        if context_keys is not None and "history" not in context_keys:
            history = None
        queued_payload = {
            "task": task,
            "input_data": input_data,
            "history": history,
            "answer_to_waiting_input": answer_to_waiting_input,
        }
        request_key = canonical_digest({"turn_id": context["turn_id"], "owner": owner})
        instruction_digest = canonical_digest(system_prompt)
        requested = {
            "task": task,
            "input": input_data,
            "completion_mode": completion_mode,
            "instructions": instruction_digest,
            "allowed_actions": actions,
            "start_paused": start_paused,
            "start_queued": start_queued,
            "answer_to_waiting_input": answer_to_waiting_input,
            "history": canonical_digest(history),
            "task_id": _task_id,
        }
        if _management_dispatch or (
            parent is not None and parent.metadata.get("management_dispatch_sha256")
        ):
            requested["management_dispatch"] = True
        is_resume = bool(run_id)
        if is_resume:
            assert parent is not None  # Resolved and owner-checked before loading credentials.
            stored_task_id = parent.metadata.get("runtime_task_id")
            if _task_id is not None and _task_id != stored_task_id:
                raise XiaoxBindingError("request_conflict", "原运行任务的宿主任务标识不能改变")
            if stored_task_id is not None and (
                (parent.metadata.get("task_context") or {}).get("task_id") != stored_task_id
            ):
                raise XiaoxBindingError("request_conflict", "原运行任务的任务绑定已改变")
            requested["task_id"] = stored_task_id
            if parent.metadata.get("runtime_gate_required") and gate is None:
                raise XiaoxBindingError("gate_required", "原任务的员工工具检查不可省略")
            if parent.metadata.get("runtime_instruction_digest") != instruction_digest:
                raise XiaoxBindingError("runtime_changed", "原任务的运行指令不能改变")
            if parent.metadata.get("runtime_completion_mode") != completion_mode:
                raise XiaoxBindingError("runtime_changed", "原任务的完成判定不能改变")
            if parent.metadata.get(METADATA_KEY, "execute") != mode:
                raise XiaoxBindingError("runtime_changed", "原任务的执行模式不能改变")
            stored_actions = parent.metadata.get("runtime_allowed_actions")
            if actions is None:
                actions = copy.deepcopy(stored_actions)
                requested["allowed_actions"] = actions
            elif actions != stored_actions:
                raise XiaoxBindingError("owner_changed", "原任务的工具授权范围不能改变")
            store._validate_goal(parent, parent.metadata.get("xiaox_runtime") or {})
        else:
            # Authorization revisions and mutable tool configuration must not
            # turn a repeated client request into a new executable task.
            seed = {
                key: context.get(key)
                for key in (
                    "tenant_id",
                    "mod_id",
                    "active_mod_id",
                    "employee_id",
                    "parent_run_id",
                    "node_id",
                    "step_id",
                    "turn_id",
                )
            }
            seed["owner"] = owner
            if _task_id is not None:
                seed["task_id"] = _task_id
            # The request ID is a persistence and billing protocol, not a brand.
            # Prefer the original namespace for all new requests. A record made
            # by the intermediate Xiaox build must keep its original ID.
            suffix = canonical_digest(seed)[:48]
            legacy_id, renamed_id = "run_codex_" + suffix, "run_xiaox_" + suffix
            legacy, renamed = repository.get(legacy_id), repository.get(renamed_id)
            if legacy is not None and renamed is not None:
                raise XiaoxBindingError(
                    "runtime_identity_conflict",
                    "同一请求存在两套任务记录，须核对原始回执，禁止重复执行",
                )
            resolved_id = renamed_id if renamed is not None else legacy_id
            if ancestor is not None:
                parent_context = ancestor.metadata.get("task_context") or {}
                context["parent_task_id"] = parent_context.get("task_id") or ancestor.run_id
                context["root_run_id"] = parent_context.get("root_run_id") or ancestor.run_id
            else:
                context["root_run_id"] = resolved_id
            context.update(task_id=_task_id or resolved_id, source="xiaox_runtime")
            parent = repository.get(resolved_id)
            if parent is not None:
                _same_owner(parent, context, owner)
                # Until the complete legacy receipt/approval protocol is migrated,
                # fail closed instead of starting a replacement task.
                if (
                    parent.intent != "xiaox.runtime"
                    or parent.metadata.get("runtime_type") != "xiaox"
                ):
                    raise XiaoxBindingError(
                        "runtime_migration_required",
                        "原请求已存在，须恢复原任务及回执，禁止重新执行",
                    )
        digest = canonical_digest(requested)
        if parent is not None:
            request = (parent.metadata.get("runtime_requests") or {}).get(request_key)
            if request is not None:
                if request.get("digest") != digest:
                    raise XiaoxBindingError("request_conflict", "同一请求标识已绑定不同任务内容")
                return _duplicate_result(parent, request, repository)
            if not is_resume:
                raise XiaoxBindingError("request_conflict", "原运行任务缺少已绑定的请求标识")
            if parent.status != "blocked":
                store._validate_control(parent)
        elif ancestor is not None:
            store._validate_control(ancestor)
        # Read-only replay and deferred execution never start paid qualification.
        deferred = (
            start_paused or start_queued or (parent is not None and parent.status == "blocked")
        )
        failure_stage = "runtime_setup"
        first_claim = False
        explicit_settings = settings is not None
        settings = settings or runtime_settings()
        required_capabilities = required_model_capabilities({"input": [input_data, history]})
        if settings.engine != "xiaox":
            return _failure(
                "runtime_not_selected", "当前部署未选择 Xiaox 运行时", run_id=resolved_id
            )
        if (
            not explicit_settings
            and settings.route is None
            and not os.environ.get("XCAGI_AGENT_RUNTIME_CONFIG", "").strip()
        ):
            if run_id and previous is None:
                raise XiaoxBindingError(
                    "runtime_changed", "原任务缺少模型路由绑定，请恢复原部署配置。"
                )
            options = {"qualify": False} if deferred else {}
            if parent is not None and not deferred and _first_queue_claim(parent, context["turn_id"]):
                first_claim = True
                options["initial_queue_claim"] = True
            from app.application.agent_runtime.model_feedback import RoutingScope
            from app.infrastructure.llm.model_router import RoutingRequest

            mod_binding = context.get("_mod_authorization")
            mod_binding = mod_binding if isinstance(mod_binding, dict) else {}
            settings = await asyncio.to_thread(
                get_account_runtime_settings,
                owner,
                previous=previous,
                task_routing=True,
                routing_request=RoutingRequest(
                    message=task,
                    tool_count=len(actions or []),
                    conversation_history_len=len(history or []),
                    profile=context.get("llm_profile"),
                    required_capabilities=required_capabilities,
                    cost_budget_units=extract_ai_cost_budget_units(context),
                ),
                routing_scope=RoutingScope(
                    repository=repository,
                    tenant_id=str(context.get("tenant_id") or ""),
                    mod_id=str(mod_binding.get("mod_id") or ""),
                ),
                **options,
            )
        surface = "employee" if context.get("employee_id") else "chat"
        if surface not in settings.surfaces:
            raise RuntimePolicyError("当前入口未启用固定 Xiaox 执行器")
        routes = () if deferred else settings.qualified_routes()
        if not deferred:
            settings.require_capabilities(required_capabilities)
        route = settings.route if deferred else routes[0]
        if route is None or settings.runtime_root is None:
            raise RuntimePolicyError("Xiaox model route and private runtime_root are required")
        authorized_routes = settings.authorized_route_identities()
        switched = first_claim and previous and (
            route.identity != previous.get("route_identity")
        )
        if is_resume and parent is not None and not switched:
            validate_model_routes(parent, authorized_routes)
        failure_stage = "runtime_admission"
        queue = None
        if start_queued:
            from app.infrastructure.xiaox.queued_runtime import (
                durable_queue,
                stage_queued_request,
            )

            queue = durable_queue(repository)
        if not is_resume:
            from app.application.agent_orchestrator.run_terminal_metrics import observed_source_sha

            policy = runtime_instructions.parse_decomposition_policy(
                runtime_instructions.DECOMPOSITION_POLICY
            )
            developer_instructions = _goal_instructions(system_prompt, policy=policy)
            parent = AgentRun(
                user_id=owner, message=task, run_id=resolved_id, intent="xiaox.runtime"
            )
            parent.metadata.update(
                runtime_type="xiaox",
                runtime_task_id=_task_id,
                runtime_context=context,
                runtime_route_identity=route.identity,
                runtime_authorized_model_routes=authorized_routes,
                runtime_route={
                    **route.runtime_identity(),
                    **(
                        {
                            "fallback_routes": [
                                item.route.runtime_identity()
                                for item in settings.authorized_fallbacks
                                if item.route is not None
                            ]
                        }
                        if settings.authorized_fallbacks
                        else {}
                    ),
                },
                runtime_gate_required=gate is not None,
                runtime_instruction_digest=instruction_digest,
                runtime_decomposition_policy=policy,
                runtime_decomposition_policy_digest=canonical_digest(policy),
                _xiaox_developer_instructions=developer_instructions,
                runtime_developer_instruction_digest=canonical_digest(developer_instructions),
                runtime_replanning_strategy_digest=canonical_digest(
                    runtime_instructions.REPLANNING_STRATEGY_PROMPT
                ),
                runtime_planning_source_sha=observed_source_sha(),
                runtime_completion_mode=completion_mode,
                runtime_completion_basis="receipts",
                **{METADATA_KEY: mode},
                runtime_allowed_actions=actions,
                runtime_employee_catalogue_bound=employee_catalogue_bound,
                _xiaox_system_prompt=system_prompt,
                _xiaox_input_data=copy.deepcopy(input_data),
                _xiaox_history=copy.deepcopy(history),
            )
            if _management_dispatch:
                # This is issued only by host admission. The tool bridge checks the
                # original operation again after a queue handoff or an explicit resume.
                if not isinstance((input_data or {}).get("employee_call"), dict) or actions != [
                    "employee.execute"
                ]:
                    raise XiaoxBindingError("invalid_request", "缺少管理端原始派工参数")
                parent.metadata["management_dispatch_sha256"] = canonical_digest(
                    input_data["employee_call"]
                )
            # Freeze the original task and trace identity before any staged/queued event.
            apply_task_context(parent, context)
            admit_runtime_request(parent, request_key, digest, context["turn_id"])
            if start_paused or start_queued:
                parent.status = "paused" if start_paused else "queued"
                parent.metadata["xiaox_runtime"] = {
                    "version": 1,
                    "generation": 0,
                    "coordinator_active": False,
                    "revoked": True,
                    "token_hashes": {},
                    "calls": {},
                    "runtime_status": "not_started",
                }
            if start_paused:
                staged = {
                    **base_runtime_result(resolved_id),
                    "execution_state": "paused",
                    "exit_status": "paused",
                    "resume_required": True,
                    "output": "任务已保存，恢复后开始执行。",
                }
                parent.final_output["xiaox_result"] = copy.deepcopy(staged)
                parent.metadata["runtime_requests"][request_key].update(
                    state="completed", result=copy.deepcopy(staged)
                )
                parent.add_event("runtime.staged", "任务已保存，等待显式恢复")
            elif start_queued:
                stage_queued_request(parent, request_key, queued_payload)
            if _interactive_chat:
                budget = interactive_query_budget(route.context_window)
                budget["active_seconds"] = settings.turn_timeout_seconds
                parent.metadata[INTERACTIVE_BUDGET_KEY] = budget
                apply_ai_budget_metadata(
                    parent, context, {"ai_cost_budget_units": budget["cost_units"]}
                )
            else:
                apply_ai_budget_metadata(parent, context)
            if error := continuation_conversation_error(parent, context):
                raise XiaoxBindingError("conversation_changed", error)
            from app.domain.task_lifecycle.control import TaskLifecycleError

            try:
                parent, created = repository.create_task_run(
                    parent, initial_only=False, queue=queue
                )
            except TaskLifecycleError as exc:
                raise XiaoxBindingError(
                    "runtime_identity_conflict", "原执行队列已有记录，须核对原始回执"
                ) from exc
            _same_owner(parent, context, owner)
            if parent.intent != "xiaox.runtime" or parent.metadata.get("runtime_type") != "xiaox":
                raise XiaoxBindingError(
                    "runtime_migration_required", "原请求已存在，须恢复原任务及回执，禁止重新执行"
                )
            if created:
                admitted = True
        assert parent is not None
        request = (parent.metadata.get("runtime_requests") or {}).get(request_key)
        if request is not None and request.get("digest") != digest:
            raise XiaoxBindingError("request_conflict", "同一请求标识已绑定不同任务内容")
        if request is not None and not admitted:
            return _duplicate_result(parent, request, repository)
        if not is_resume and admitted:
            publish_admitted_chat_run(resolved_id, str(context["turn_id"]), queued=start_queued)
        if start_paused:
            return dict(public_runtime_result(parent.final_output["xiaox_result"]))
        if start_queued and not is_resume:
            from app.application.agent_orchestrator.task_dispatcher import (
                notify_agent_task_dispatcher,
            )

            notify_agent_task_dispatcher()
            return dict(public_runtime_result(parent.final_output["xiaox_result"]))
        if is_resume:
            queue_resume = start_queued or parent.status == "blocked"
            if queue_resume:
                from app.infrastructure.xiaox.queued_runtime import stage_queued_request

            if parent.status == "blocked":
                from app.application.agent_runtime.xiaox_runtime import _resume_error

                rows = store.receipt_snapshot(resolved_id)
                binding = store.get(resolved_id)
                if error := _resume_error(store, binding, rows):
                    raise XiaoxBindingError("reconciliation_required", error)
                parent = binding.run

            def claim(run: AgentRun, _metadata: dict[str, Any]) -> None:
                nonlocal admitted
                admitted = False
                if switched:
                    if not _first_queue_claim(run, context["turn_id"]) or run.metadata.get("runtime_route") != previous:
                        raise XiaoxBindingError("binding_conflict", "原任务已开始，不能更换模型")
                    validate_model_routes(run, [previous["route_identity"], *(
                        row["route_identity"] for row in previous.get("fallback_routes", [])
                    )])
                    run.metadata.update(runtime_route_identity=route.identity,
                                        runtime_route=route.runtime_identity(),
                                        runtime_authorized_model_routes=authorized_routes)
                    run.add_event("runtime.model.switched", "供应商额度不足，已切换备用模型。",
                                  {"from": previous["model"], "to": route.model})
                validate_model_routes(run, authorized_routes)
                requests = run.metadata.setdefault("runtime_requests", {})
                if request_key in requests:
                    if requests[request_key].get("digest") != digest:
                        raise XiaoxBindingError(
                            "request_conflict", "同一请求标识已绑定不同任务内容"
                        )
                    return
                if len(requests) >= 256:
                    raise XiaoxBindingError("request_limit", "运行任务已达到续跑请求上限")
                # Old bindings authorize only their original model. Normalize
                # that exact authorization under the existing SQL claim lock.
                run.metadata.setdefault("runtime_authorized_model_routes", authorized_routes)
                if isinstance(_metadata.get("runtime_config"), dict):
                    _metadata["runtime_config"].setdefault(
                        "authorized_model_routes", authorized_routes
                    )
                admit_runtime_request(run, request_key, digest, context["turn_id"])
                if queue_resume:
                    stage_queued_request(run, request_key, queued_payload)
                else:
                    admitted = True

            if queue_resume:
                from app.application.agent_orchestrator.task_dispatcher import (
                    notify_agent_task_dispatcher,
                )
                from app.infrastructure.xiaox.queued_runtime import enqueue_resume

                queued = enqueue_resume(store, parent, claim)
                admitted = True
                publish_admitted_chat_run(resolved_id, str(context["turn_id"]), queued=True)
                notify_agent_task_dispatcher()
                return dict(public_runtime_result(queued.final_output["xiaox_result"]))
            claimed = store.update(resolved_id, claim)
            if not admitted:
                return _duplicate_result(
                    claimed.run, claimed.run.metadata["runtime_requests"][request_key], repository
                )
            publish_admitted_chat_run(resolved_id, str(context["turn_id"]))
        failure_stage = "runtime_startup"
        from fastapi import FastAPI

        from app.infrastructure.xiaox import XiaoxTransportConfig
        from app.infrastructure.xiaox.mcp_server import MCP_PATH
        from app.infrastructure.xiaox.mcp_server import router as mcp_router
        from app.infrastructure.xiaox.model_gateway import MODEL_PATH
        from app.infrastructure.xiaox.model_gateway import router as model_router

        app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
        app.state.xiaox_binding_store = store
        app.state.xiaox_run_id = resolved_id
        bridge = XiaoxToolBridge(store, gate=gate, run_id=resolved_id)
        app.state.xiaox_tool_bridge = bridge
        app.state.xiaox_model_route = route
        app.state.xiaox_model_routes = routes
        qualified_settings = {
            candidate.route.identity: candidate
            for candidate in (settings, *settings.authorized_fallbacks)
            if candidate.route is not None
        }
        app.state.xiaox_require_model_capabilities = lambda candidate, required: qualified_settings[
            candidate.identity
        ].require_capabilities(required)
        app.include_router(model_router)
        app.include_router(mcp_router)
        # Read the original host-issued budget after queue handoff or resume.
        # A subsequent user message cannot replenish the same run allowance.
        interactive = parent.metadata.get(INTERACTIVE_BUDGET_KEY)
        turn_seconds = settings.turn_timeout_seconds
        model_config = route.runtime_identity()
        if parent.metadata.get("runtime_completion_basis") == "receipts":
            model_config["completion_basis"] = "receipts"
        if interactive is not None:
            turn_seconds = min(turn_seconds, interactive["active_seconds"])
            model_config["max_model_calls"] = min(
                route.max_model_calls, interactive["model_calls"]
            )
        with LocalRuntimeServer(app) as server:
            config = XiaoxTransportConfig(
                runtime_root=settings.runtime_root,
                scope_id=resolved_id,
                model=route.model,
                provider_url=server.url + MODEL_PATH.removesuffix("/responses"),
                provider_token="placeholder-runtime-grant",  # replaced before transport starts
                mcp_url=server.url + MCP_PATH,
                mcp_token="placeholder-runtime-grant",  # replaced before transport starts
                context_window=route.context_window,
                auto_compact_token_limit=route.context_window - route.max_output_tokens,
                codex_bin=settings.codex_bin,
                turn_timeout_seconds=turn_seconds,
            )
            failure_stage = "runtime_execution"
            runtime_invoked = True
            result = await run_xiaox_agent(
                run_id=resolved_id,
                task=task,
                system_prompt=_frozen_developer_instructions(parent, system_prompt),
                config=config,
                binding_store=store,
                history=history,
                input_data=input_data,
                completion_mode=completion_mode,
                allowed_actions=actions,
                runtime_config={
                    **model_config,
                    "gate_required": gate is not None,
                    "authorized_model_routes": authorized_routes,
                },
                answer_to_waiting_input=answer_to_waiting_input,
                tool_bridge=bridge,
                on_event=(lambda event: on_event(public_runtime_result(event)))
                if on_event
                else None,
            )
        failure_stage = "runtime_persistence"
        result = dict(public_runtime_result(result))
        try:
            record_runtime_request_result(store, resolved_id, request_key, result)
        except _GATEWAY_OPERATIONAL_ERRORS as exc:
            _log_gateway_failure(failure_stage, exc, run_id=resolved_id, admitted=admitted)
            return request_persistence_uncertain(result)
        return result
    except asyncio.CancelledError:
        if store is not None and admitted:
            try:
                store.update(
                    resolved_id,
                    lambda run, metadata: run.metadata["runtime_requests"][request_key].update(
                        state="interrupted"
                    ),
                )
            except _GATEWAY_OPERATIONAL_ERRORS as exc:
                _log_gateway_failure("runtime_persistence", exc, run_id=resolved_id, admitted=True)
        raise
    except (
        AgentModAuthorizationError,
        RuntimePolicyError,
        XiaoxBindingError,
        SubtaskContractError,
    ) as exc:
        result = _failure(
            getattr(exc, "code", "runtime_policy_blocked"), str(exc), run_id=resolved_id
        )
        if isinstance(exc, (RuntimePolicyError, SubtaskContractError)) and not admitted:
            result["execution_state"] = "blocked"
        if isinstance(exc, RuntimePolicyError):
            apply_setup_failure(
                result, exc, stage=failure_stage, admitted=admitted,
                resuming=bool(run_id), has_parent=parent is not None,
            )
    except _GATEWAY_OPERATIONAL_ERRORS as exc:
        kind = _log_gateway_failure(
            failure_stage,
            exc,
            run_id=resolved_id if admitted or not run_id else "",
            admitted=admitted,
        )
        result = _failure(
            "runtime_unavailable", "运行未能完成，原任务状态与回执已保留", run_id=resolved_id
        )
        result.update(failure_stage=failure_stage, failure_kind=kind)
        if runtime_invoked:
            # A failed transport or teardown is not proof that the executor did nothing.
            result.update(execution_state="unknown", reconciliation_required=True)
        elif admitted and not run_id and failure_stage == "runtime_startup":
            # A newly committed parent never entered the executor. Do not infer this
            # for a resumed parent or a potentially ambiguous admission commit.
            result.update(execution_state="blocked", execution_started=False)
    if store is not None and admitted:
        try:
            record_runtime_request_result(
                store, resolved_id, request_key, result, failed_before_execution=not runtime_invoked
            )
        except _GATEWAY_OPERATIONAL_ERRORS as exc:
            _log_gateway_failure("runtime_persistence", exc, run_id=resolved_id, admitted=admitted)
            result = request_persistence_uncertain(result)
    return dict(public_runtime_result(result))


def run_runtime_task(**kwargs: Any) -> dict[str, Any]:
    """Synchronous product seam; keep authenticated context across an existing event loop."""
    from app.utils.async_runtime import run_coroutine_sync

    return dict(run_coroutine_sync(run_runtime_task_async(**kwargs)))


__all__ = ["public_runtime_result", "run_runtime_task", "run_runtime_task_async"]
