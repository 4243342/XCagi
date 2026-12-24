"""员工运行时：风险、感知、记忆、认知与行动；agent 工具和授权解析失败时拒绝执行。"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.application.agent_runtime.pipeline import memory_capture_enabled
from app.application.employee_runtime import executor as _ex
from app.application.employee_runtime.chat_results import (
    is_collaboration_context_payload,
    is_interactive_chat_payload,
)
from app.application.employee_runtime.loader import (
    available_pack_summaries,
    build_employee_context,
    company_duty_pack,
    load_employee_pack_from_disk,
    parse_employee_config_v2,
    resolve_employee_identifier,
    resolve_pack_dir,
)
from app.application.employee_runtime.memory import EmployeeMemoryManager, MemoryContext
from app.application.employee_runtime.office_workers import (
    is_deterministic_office_worker,
    is_trusted_workbook_pack,
)
from app.application.employee_runtime.result_builders import (
    build_blocked_result,
    build_cognition_failed_result,
    summarize_employee_result,
)
from app.application.employee_runtime.result_verifier import pending_employee_result
from app.application.employee_runtime.risk_gate import gate_action_or_block
from app.domain.employee.memory_scope import MemoryScope
from app.utils.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)


def _employee_gate_contract(
    manifest: dict[str, Any],
    config: dict[str, Any],
    tools: list[dict[str, Any]],
) -> str:
    from app.infrastructure.xiaox.binding import canonical_digest

    return canonical_digest({"manifest": manifest, "config": config, "tools": tools})


class EmployeeAgent:
    """单个已安装 employee_pack 的运行时实例。"""

    def __init__(self, employee_id: str) -> None:
        self.employee_id = str(employee_id or "").strip()

    # ---- 钩子：子阶段在后续 Phase 增强（P1 tool_scope/guard、P2 perception） ----
    def _build_agent_tools(
        self,
        manifest: dict[str, Any],
        config: dict[str, Any],
        runtime_context: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """工具解析失败时拒绝全部工具。"""
        try:
            from app.application.employee_runtime.tool_scope import (
                resolve_employee_tools,
            )

            return resolve_employee_tools(self.employee_id, manifest, config, runtime_context)
        except RECOVERABLE_ERRORS:
            logger.debug("build agent tools denied", exc_info=True)
            return []

    def _build_chat_tools(
        self,
        manifest: dict[str, Any],
        config: dict[str, Any],
        runtime_context: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Interactive chat only receives explicitly declared read-only tools."""
        try:
            from app.application.employee_runtime.tool_scope import (
                resolve_employee_chat_tools,
            )

            return resolve_employee_chat_tools(
                self.employee_id, manifest, config, runtime_context
            )
        except RECOVERABLE_ERRORS:
            logger.debug("build chat tools denied", exc_info=True)
            return []

    def _build_agent_gate(
        self,
        manifest: dict[str, Any],
        config: dict[str, Any],
        workspace_root: str | None,
        runtime_context: dict[str, Any] | None = None,
    ) -> Any:
        """Keep employee file policy; durable child tasks own business approvals."""
        try:
            from app.application.employee_runtime.workspace_guard import (
                build_employee_gate,
            )

            gate = build_employee_gate(self.employee_id, manifest, config, workspace_root)
            # A successfully loaded pack may declare no extra workspace rules.
            # Keep that explicit verdict distinct from a missing/unrestored gate;
            # the canonical action schema and actor permission still apply.
            return gate if gate is not None else lambda name, args: {"ok": True}
        except RECOVERABLE_ERRORS:
            logger.exception("employee authorization initialization failed closed")
            return lambda name, args: {
                "ok": False,
                "reason": "工具授权初始化失败，未执行",
            }

    def _run_upstream_collaboration(
        self,
        task: str,
        payload: dict[str, Any],
        manifest: dict[str, Any],
        config: dict[str, Any],
        runtime_context: dict[str, Any] | None = None,
        authenticated_user_id: int = 0,
    ) -> dict[str, Any] | None:
        if (runtime_context or {}).get("employee_collaboration_skip") is True:
            return None
        try:
            from app.application.employee_runtime.metrics import record_orchestration
            from app.application.employee_runtime.orchestrator import (
                EmployeeOrchestrator,
            )

            orch = EmployeeOrchestrator()
            skill = (runtime_context or {}).get("_management_skill_id")
            node = "skill:" + skill if isinstance(skill, str) else self.employee_id
            deps = orch.depends_on(node, manifest, config)
            if not deps:
                return None
            record_orchestration(self.employee_id)
            trusted = dict(runtime_context or {})
            try:
                trusted_user_id = int(trusted.get("user_id") or 0)
            except (TypeError, ValueError):
                trusted_user_id = 0
            trusted.update(
                task=task,
                employee_id=self.employee_id,
                user_id=trusted_user_id if trusted_user_id > 0 else authenticated_user_id,
                workspace_root=trusted.get("workspace_root") or payload.get("workspace_root"),
                session_id=trusted.get("session_id") or payload.get("session_id"),
            )
            return orch.run_upstream(
                self.employee_id,
                task,
                manifest=manifest,
                config=config,
                runtime_context=trusted,
            )
        except ImportError:
            logger.exception("employee collaboration runtime unavailable")
            return {
                "skipped": False,
                "success": False,
                "error_code": "employee_collaboration_unavailable",
                "message": "声明的上游员工协作不可用，已阻止当前员工继续执行",
            }
        except RECOVERABLE_ERRORS:
            logger.exception("required employee collaboration failed")
            return {
                "skipped": False,
                "success": False,
                "error_code": "employee_collaboration_failed",
                "message": "声明的上游员工协作失败，已阻止当前员工继续执行",
            }

    def _perceive(self, config: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
        try:
            from app.application.employee_runtime.perception import PerceptionPipeline

            return PerceptionPipeline(config).process(payload)
        except ImportError:
            return _ex._perception_real(config, payload)
        except RECOVERABLE_ERRORS:
            logger.debug("perception fallback", exc_info=True)
            return _ex._perception_real(config, payload)

    # ---- 系统提示词注入记忆 ----
    @staticmethod
    def _append_system_suffix(config: dict[str, Any], suffix: str) -> dict[str, Any]:
        if not suffix:
            return config
        import copy

        new_cfg = copy.deepcopy(config)
        cog = new_cfg.get("cognition")
        if not isinstance(cog, dict):
            cog = {}
            new_cfg["cognition"] = cog
        agent = cog.get("agent")
        if not isinstance(agent, dict):
            agent = {}
            cog["agent"] = agent
        base = str(agent.get("system_prompt") or "")
        agent["system_prompt"] = (base + "\n\n" + suffix) if base else suffix
        return new_cfg

    @classmethod
    def _augment_config_with_memory(
        cls, config: dict[str, Any], mem_ctx: MemoryContext
    ) -> dict[str, Any]:
        return cls._append_system_suffix(config, mem_ctx.as_system_suffix())

    @classmethod
    def _augment_config_with_knowledge(
        cls,
        config: dict[str, Any],
        manifest: dict[str, Any],
        task: str,
        employee_id: str,
        runtime_context: dict[str, Any] | None,
    ) -> dict[str, Any]:
        from app.application.employee_runtime.knowledge_context import (
            employee_knowledge_context,
        )

        try:
            suffix = employee_knowledge_context(
                employee_id, manifest, task, runtime_context
            )
        except RECOVERABLE_ERRORS:
            logger.debug("employee knowledge recall skipped", exc_info=True)
            return config
        return cls._append_system_suffix(config, suffix)

    @classmethod
    def _augment_config_with_persona(cls, config: dict[str, Any], user_id: int) -> dict[str, Any]:
        """按 SSOT(小C+平台员工共享 Persona)给员工 system_prompt 附加用户人格风格段。

        只取「怎么说话」(四轴风格),保留员工自身岗位身份。fail-safe:无风格则原样返回。
        """
        from app.application.persona_style_inject import persona_style_for_user

        style = persona_style_for_user(user_id)
        if not style:
            return config
        return cls._append_system_suffix(config, "对当前用户的沟通风格：" + style)

    @staticmethod
    def _summarize(result: dict[str, Any]) -> str:
        return summarize_employee_result(result)

    # ---- 主入口 ----
    def run(
        self,
        task: str,
        input_data: dict[str, Any] | None = None,
        *,
        user_id: int = 0,
        workspace_root: str | None = None,
        session_id: str | None = None,
        runtime_context: dict[str, Any] | None = None,
        on_event: Callable[[dict[str, Any]], Any] | None = None,
        scoped_workbook: bool = False,
        pack_entry: str | None = None,
    ) -> dict[str, Any]:
        employee_id = resolve_employee_identifier(self.employee_id)
        self.employee_id = employee_id
        t0 = time.perf_counter()
        payload = dict(input_data or {})
        payload.pop("workspace_root", None)
        trusted_context = dict(runtime_context or {})
        trusted_context.pop("_management_skill_id", None)
        if user_id:
            trusted_context.setdefault("user_id", user_id)
        from app.mod_sdk.data_key_audit import employee_admission_denial, is_audit_employee

        if denial := employee_admission_denial(employee_id, trusted_context, payload=payload):
            return denial

        from app.application.employee_runtime.management_skills import management_dispatch_input

        try:
            management_input = management_dispatch_input(
                employee_id, task, payload, trusted_context, pack_entry
            )
        except (ValueError, TypeError, OSError) as exc:
            return {
                "success": False,
                "error_code": "management_dispatch_required",
                "error": str(exc),
            }

        from app.application.admin_control.solution_reception import reception_action

        solution_task = bool(management_input and reception_action(employee_id, management_input))
        if session_id:
            trusted_context.setdefault("session_id", session_id)
        for key in (
            "invoke_mode",
            "mode",
            "source",
            "client_surface",
            "root_employee_id",
            "upstream_outputs",
            "skip_collaboration",
        ):
            payload.pop(key, None)
        for key in ("invoke_mode", "source", "client_surface"):
            if trusted_context.get(key):
                payload[key] = trusted_context[key]
        if trusted_context.get("employee_collaboration_run") is True:
            outputs = trusted_context.get("node_outputs")
            payload.update(
                invoke_mode="collaboration_context",
                source="employee_collaboration",
                client_surface="employee_runtime",
                root_employee_id=str(trusted_context.get("employee_id") or employee_id),
                upstream_outputs=dict(outputs) if isinstance(outputs, dict) else {},
                skip_collaboration=True,
            )
        elif trusted_context.get("employee_collaboration_skip") is True:
            payload["skip_collaboration"] = True
        if workspace_root:
            payload["workspace_root"] = workspace_root
        logger.info("employee_agent_run task_len=%s", len(task or ""))
        try:
            from app.application.employee_runtime.task_continuity import (
                continuity_command,
                retired_continuity_command,
            )

            # A retired command has no execution or data-read path. Preserve its
            # original explicit rejection before asking about any parent ledger;
            # canonical commands and historical reads still need every gate.
            if not scoped_workbook and workspace_root:
                command = continuity_command(task, payload)
                if command is not None and (rejected := retired_continuity_command(command)):
                    return rejected
            from app.application.employee_runtime.agent_runner import _employee_runtime_context
            from app.infrastructure.xiaox.hierarchy_tools import (
                narrow_hierarchy_actions,
                scoped_hierarchy_data,
            )

            _, _, context_keys = narrow_hierarchy_actions(
                _employee_runtime_context(employee_id, trusted_context, workspace_root), None, None
            )
            trusted_context = scoped_hierarchy_data(trusted_context, context_keys) or {}
            payload = scoped_hierarchy_data(payload, context_keys) or {}
            pack = company_duty_pack(employee_id, trusted_context)
            if pack is None:
                try:
                    pack = load_employee_pack_from_disk(employee_id)
                except (ValueError, OSError) as exc:
                    # Pack lookup happens before any model, tool or business side effect.
                    detail = str(exc) or f"员工包未安装：{employee_id}"
                    hints = available_pack_summaries(limit=8)
                    if hints:
                        detail = f"{detail}。当前可用员工包（ID（名称））：{'、'.join(hints)}"
                    logger.info("employee pack pre-execution refusal %s: %s", employee_id, detail)
                    return {
                        "employee_id": employee_id,
                        "duration_ms": round((time.perf_counter() - t0) * 1000, 3),
                        "success": False,
                        "error_code": "employee_pack_not_found",
                        "error": detail,
                        "message": detail,
                        "outcome": "failed",
                        "execution_state": "failed",
                        "execution": {"outcome": "not_executed", "committed": False},
                        "effect": "none",
                    }
            from app.application.employee_runtime.tool_scope import store_employee_denial

            if denial := store_employee_denial(
                [str(pack.get("pack_id") or employee_id)], payload, trusted_context
            ):
                return denial
            if scoped_workbook and not is_trusted_workbook_pack(employee_id, pack):
                return {
                    "success": False,
                    "error_code": "workbook_worker_untrusted",
                    "error": "受控工作簿操作需要可信的直接执行员工",
                }
            manifest = pack.get("manifest") or {}
            from app.mod_sdk.product_plane import employee_execution_block_reason

            boundary_reason = employee_execution_block_reason(employee_id, manifest, trusted_context)
            if boundary_reason:
                return {
                    "employee_id": employee_id,
                    "pack": {"id": pack["pack_id"], "version": pack.get("version")},
                    "duration_ms": round((time.perf_counter() - t0) * 1000, 3),
                    "success": False,
                    "blocked_by_product_plane": True,
                    "error": boundary_reason,
                    "error_code": "control_plane_employee_not_available",
                    "retryable": False,
                    "executed_at": datetime.now(UTC).isoformat(),
                }
            pack_root = Path(str(pack.get("pack_dir") or resolve_pack_dir(employee_id) or ""))
            skill_id = payload.pop("management_skill_id", None)
            owner_root = pack_root
            if skill_id is not None:
                from app.application.employee_runtime.management_skills import load_management_skill

                try:
                    if pack_entry or scoped_workbook or "assignments" in payload:
                        raise ValueError("管理技能不可改选其他执行入口")
                    manifest, pack_root = load_management_skill(
                        employee_id, pack, skill_id, trusted_context
                    )
                except (OSError, ValueError, TypeError, KeyError) as exc:
                    return {
                        "success": False,
                        "error_code": "management_skill_denied",
                        "error": str(exc),
                    }
                trusted_context["_management_skill_id"] = skill_id
                # The caller may supply business fields, never select an extra
                # specialized handler from the owning employee's wider catalog.
                if payload.get("handler") == "specialized":
                    from app.mod_sdk.employee_specialized_tools import get_employee_tools

                    if payload.get("tool") not in ["list_tools", *get_employee_tools(skill_id)]:
                        return {"success": False, "error_code": "management_skill_tool_denied"}
            from app.application.employee_runtime.management_skills import management_role_context

            role_context = management_role_context(
                employee_id, skill_id, owner_root, manifest, payload, trusted_context
            )
            if role_context is not None:
                return role_context
            config = parse_employee_config_v2(manifest)
            declared_config = deepcopy(config)
            actions_cfg = _ex._normalize_actions_cfg(config)
            handler_list = _ex._handler_list(actions_cfg)
            upstream: dict[str, Any] | None = None

            gate = gate_action_or_block(employee_id, manifest, handler_list, trusted_context)
            if not gate.get("ok"):
                from app.application.employee_runtime.metrics import record_employee_run

                record_employee_run(
                    employee_id,
                    success=False,
                    blocked=True,
                    task=task,
                    summary=str(gate.get("reason") or gate.get("message") or ""),
                )
                return self._blocked_result(pack, task, handler_list, gate, t0)

            mixed_skill = bool(skill_id) and len(handler_list) > 1
            if mixed_skill and payload.get("handler") == "specialized":
                handler_list = ["agent"]
                actions_cfg = {**actions_cfg, "handlers": handler_list}
                config = {**config, "actions": actions_cfg}
            elif pack_entry or mixed_skill:
                # The mounted URL names one registered business script. Preserve
                # its flat payload and handler choice after the original risk gate.
                entry = manifest["module"] if mixed_skill else pack_entry
                if (
                    not isinstance(entry, str)
                    or not entry.isidentifier()
                    or not (pack_root / "backend" / "employees" / f"{entry}.py").is_file()
                ):
                    return {"success": False, "error_code": "employee_pack_entry_unavailable"}
                direct = actions_cfg.get("direct_python") or {}
                selected = (
                    payload.get("handler")
                    if payload.get("handler") in handler_list
                    else handler_list[0]
                )
                use_agent = (
                    selected == "agent" and direct.get("implementation") != "employee_module"
                )
                handler_list = ["agent" if use_agent else "direct_python"]
                actions_cfg = {
                    **actions_cfg,
                    "handlers": handler_list,
                    "direct_python": {**direct, "module": entry},
                }
                config = {**config, "actions": actions_cfg}

            from app.application.employee_runtime.task_continuity import (
                continuity_requested,
                maybe_continue_employee_task,
            )
            from app.domain.employee.trigger_binding import event_repair_limits

            patch_tokens, patch_steps, _escalate = event_repair_limits(trusted_context)
            if patch_tokens or patch_steps:
                from app.application.employee_runtime.orchestrator import EmployeeOrchestrator

                # Only the durable native Agent runtime has a verifiable lifetime
                # model/tool budget. Do not escape into direct code or a second loop.
                if (
                    handler_list != ["agent"]
                    or pack_entry
                    or scoped_workbook
                    or "assignments" in payload
                    or continuity_requested(task, payload)
                    or EmployeeOrchestrator().depends_on(employee_id, manifest, config)
                ):
                    return self._cognition_failed_result(
                        pack,
                        task,
                        handler_list,
                        {
                            "error_code": "employee_patch_budget_runtime_unsupported",
                            "error": "当前修复执行器不能证明专项预算，需人工核对",
                            "retryable": False,
                        },
                        t0,
                    )

            if not pack_entry and "assignments" in payload:
                if (
                    not isinstance(payload["assignments"], list)
                    or scoped_workbook
                    or is_interactive_chat_payload(payload)
                    or is_collaboration_context_payload(payload)
                    or trusted_context.get("_employee_assignment_plan") is True
                    or continuity_requested(task, payload)
                ):
                    return {
                        "success": False,
                        "error_code": "employee_assignment_scope_denied",
                        "message": "拆分提案不能与只读上下文、专用制表、续跑或已有拆分混用",
                    }
                from app.application.employee_runtime.orchestrator import EmployeeOrchestrator

                return EmployeeOrchestrator().run_with_dependencies(
                    employee_id,
                    task,
                    assignments=payload["assignments"],
                    runtime_context=trusted_context,
                )

            if not pack_entry and not scoped_workbook and continuity_requested(task, payload):
                from app.application.employee_runtime.agent_runner import (
                    _xiaox_employee_tool_scope,
                )

                continuity_tools = (
                    []
                    if is_interactive_chat_payload(payload)
                    or is_collaboration_context_payload(payload)
                    else self._build_agent_tools(manifest, declared_config, trusted_context)
                )
                continuity_gate = self._build_agent_gate(
                    manifest, declared_config, workspace_root, trusted_context
                )
                if continuity_gate is None:
                    return self._cognition_failed_result(
                        pack,
                        task,
                        handler_list,
                        {"error": "员工工具授权门未恢复", "error_code": "gate_required"},
                        t0,
                    )
                actions, check = _xiaox_employee_tool_scope(continuity_tools, continuity_gate)
                narrowed, restricted, _ = narrow_hierarchy_actions(
                    _employee_runtime_context(employee_id, trusted_context, workspace_root),
                    actions,
                    check,
                )
                assert narrowed is not None and restricted is not None
                continuity_context = {
                    **trusted_context,
                    "employee_id": employee_id,
                    "employee_tool_allowlist": narrowed,
                    "_employee_gate_contract": _employee_gate_contract(
                        manifest, declared_config, continuity_tools
                    ),
                }
                if workspace_root:
                    continuity_context["workspace_root"] = workspace_root
                routed = maybe_continue_employee_task(
                    employee_id,
                    task,
                    payload,
                    user_id=user_id,
                    session_id=session_id,
                    workspace_root=workspace_root,
                    runtime_context=continuity_context,
                    gate=restricted,
                )
                if routed is not None:
                    return routed

            if _ex._execution_handlers_conflict(handler_list):
                return self._cognition_failed_result(
                    pack,
                    task,
                    handler_list,
                    {
                        "error": "执行器配置包含重复执行或混合 Agent，未执行",
                        "error_code": "employee_runtime_handlers_unsupported",
                        "retryable": False,
                    },
                    t0,
                )

            if (
                not pack_entry
                and not scoped_workbook
                and not solution_task
                and not is_interactive_chat_payload(payload)
                and not is_collaboration_context_payload(payload)
            ):
                upstream = self._run_upstream_collaboration(
                    task,
                    payload,
                    manifest,
                    config,
                    trusted_context,
                    authenticated_user_id=user_id,
                )
            if upstream and upstream.get("success") is False:
                from app.application.employee_runtime.metrics import record_employee_run

                message = str(upstream.get("message") or "上游员工协作未完成，当前员工未执行")
                record_employee_run(
                    employee_id,
                    success=False,
                    blocked=True,
                    task=task,
                    summary=message,
                )
                return {
                    "employee_id": employee_id,
                    "duration_ms": round((time.perf_counter() - t0) * 1000, 3),
                    "success": False,
                    "error_code": str(
                        upstream.get("error_code") or "employee_collaboration_failed"
                    ),
                    "error": message,
                    "collaboration": upstream,
                    "executed_at": datetime.now(UTC).isoformat(),
                }
            if upstream and upstream.get("node_outputs"):
                payload["upstream_outputs"] = upstream["node_outputs"]
                payload["collaboration"] = {
                    "plan_id": upstream.get("plan_id"),
                    "success": upstream.get("success"),
                    "node_results": upstream.get("node_results"),
                }

            from app.infrastructure.tenant_scope import current_tenant_id

            tenant = current_tenant_id()
            declared_tenant = trusted_context.get("tenant_id")
            if tenant is None:
                tenant = declared_tenant
            elif declared_tenant is not None and str(declared_tenant) != str(tenant):
                # Do not read or write memory if trusted runtime scopes conflict.
                tenant = None
            declared_actor = trusted_context.get("local_user_id") or trusted_context.get("user_id")
            if declared_actor is not None and str(declared_actor) != str(user_id):
                tenant = None
            scope = MemoryScope.from_config(employee_id, config, tenant_id=tenant)
            memory_mgr = EmployeeMemoryManager(
                scope,
                provenance={
                    **{
                        key: trusted_context[key]
                        for key in (
                            "run_id",
                            "agent_run_id",
                            "employee_run_id",
                            "task_id",
                            "node_id",
                        )
                        if key in trusted_context
                    },
                    "pack_id": pack.get("pack_id"),
                    "pack_version": pack.get("version"),
                },
            )
            mem_ctx = (
                memory_mgr.recall(task, user_id=user_id, session_id=session_id)
                if context_keys is None or "memory_context" in context_keys
                else MemoryContext()
            )
            config = self._augment_config_with_memory(config, mem_ctx)
            config = self._augment_config_with_persona(config, user_id)
            config = self._augment_config_with_knowledge(
                config, manifest, task, employee_id, trusted_context
            )

            build_employee_context(employee_id, payload)
            perceived = self._perceive(config, payload)

            context_reply = is_collaboration_context_payload(payload)
            explicit_skill_tool = (
                bool(skill_id) and payload.get("handler") == "specialized" and not context_reply
            )
            reply_only = context_reply or (
                not explicit_skill_tool
                and (
                    is_interactive_chat_payload(payload)
                    or bool(handler_list)
                    and set(handler_list) <= {"echo", "llm_md"}
                )
            )
            defer_cognition = reply_only or ("agent" in handler_list and not explicit_skill_tool)
            file_path_fast = str(payload.get("file_path") or payload.get("path") or "").strip()
            direct_only = (
                not reply_only
                and handler_list == ["direct_python"]
                and (
                    bool(pack_entry)
                    or solution_task
                    or bool(skill_id)
                    or bool(file_path_fast)
                    or is_audit_employee(employee_id)
                    or is_deterministic_office_worker(employee_id, handler_list)
                )
            )
            if direct_only or explicit_skill_tool:
                reasoning: dict[str, Any] = {
                    "input": management_input
                    if mixed_skill
                    else dict(input_data or {})
                    if pack_entry
                    else dict(payload),
                    "reasoning": "",
                    "skipped_cognition": True,
                    **{
                        k: payload[k] for k in ("file_path", "path", "user_request") if k in payload
                    },
                }
            else:
                memory = _ex._memory_light({"employee_id": employee_id})
                reasoning = (
                    _ex._cognition_fhd(config, perceived, memory, task, defer_to_runtime=True)
                    if defer_cognition
                    else _ex._cognition_fhd(config, perceived, memory, task)
                )
                if reasoning.get("error") and handler_list != ["direct_python"]:
                    return self._cognition_failed_result(pack, task, handler_list, reasoning, t0)

            agent_tools = (
                []
                if context_reply
                else self._build_chat_tools(manifest, config, trusted_context)
                if reply_only
                else self._build_agent_tools(manifest, config, trusted_context)
                if defer_cognition
                else None
            )
            agent_gate = (
                self._build_agent_gate(manifest, config, workspace_root, trusted_context)
                if defer_cognition
                else None
            )
            if defer_cognition:
                trusted_context["_employee_gate_contract"] = _employee_gate_contract(
                    manifest,
                    declared_config,
                    agent_tools or [],
                )
            if reply_only:
                from app.application.employee_runtime.agent_runner import run_agent_handler

                receipt = run_agent_handler(
                    actions_cfg,
                    reasoning,
                    task,
                    employee_id,
                    tools=agent_tools or [],
                    workspace_root=workspace_root,
                    gate=agent_gate,
                    runtime_context=trusted_context,
                    on_event=on_event,
                    completion_mode="reply",
                )
                handler = "collaboration_context" if context_reply else "interactive_chat"
                result = {
                    "task": task,
                    "handlers": handler_list,
                    "outputs": [{**receipt, "handler": handler}],
                    "summary": "collaboration context"
                    if context_reply
                    else "interactive chat reply",
                }
            else:
                result = _ex._actions_fhd(
                    config,
                    reasoning,
                    task,
                    employee_id,
                    pack_root,
                    workspace_root,
                    agent_tools=agent_tools,
                    **({"pack_request": True} if pack_entry else {}),
                    **(
                        {
                            "skill_owner_root": owner_root,
                            "skill_id": skill_id,
                            "skill_manifest": manifest,
                        }
                        if skill_id
                        else {}
                    ),
                    agent_gate=agent_gate,
                    runtime_context=trusted_context,
                    on_event=on_event,
                )
            duration_ms = round((time.perf_counter() - t0) * 1000, 3)
            ok = _ex._handlers_execution_ok(result)
            pending = pending_employee_result(result)

            from app.application.employee_runtime.metrics import record_employee_run

            record_employee_run(
                employee_id,
                success=ok,
                task=task,
                summary=self._summarize(result),
                execution_state=str(pending.get("execution_state") or ""),
            )
            if not ok and not pending:
                try:
                    from app.application.employee_runtime.triggers import (
                        publish_employee_task_failed,
                    )

                    publish_employee_task_failed(
                        employee_id,
                        task=task,
                        message=self._summarize(result),
                        extra={
                            "duration_ms": duration_ms,
                            # A failed remediation is evidence for escalation, not
                            # a new unbounded chain of employee repair events.
                            "retryable": trusted_context.get("source") != "employee_trigger"
                            and not trusted_context.get("_employee_event_binding"),
                        },
                        runtime_context=trusted_context,
                    )
                except RECOVERABLE_ERRORS:
                    logger.debug("publish task failed event skipped", exc_info=True)

            if not pending and not context_reply and memory_capture_enabled(trusted_context):
                memory_mgr.remember(
                    task,
                    self._summarize(result),
                    user_id=user_id,
                    session_id=session_id,
                    success=ok,
                )
            return {
                "employee_id": employee_id,
                "pack": {"id": pack["pack_id"], "version": pack.get("version")},
                "duration_ms": duration_ms,
                "success": ok,
                "result": result,
                "executed_at": datetime.now(UTC).isoformat(),
                "source": "employee_runtime.local",
                **({"management_skill_id": skill_id} if skill_id else {}),
                "memory_used": mem_ctx.has_content,
                "collaboration_upstream": (
                    upstream if upstream and not upstream.get("skipped") else None
                ),
                **pending,
            }
        except RECOVERABLE_ERRORS:
            duration_ms = round((time.perf_counter() - t0) * 1000, 3)
            logger.exception("employee_agent_run failed")
            return {
                "employee_id": employee_id,
                "duration_ms": duration_ms,
                "success": False,
                "error": "员工运行失败，请查看服务日志",
                "executed_at": datetime.now(UTC).isoformat(),
            }

    # ---- 结果构造（与历史结构一致） ----
    def _blocked_result(
        self,
        pack: dict[str, Any],
        task: str,
        handler_list: list[str],
        gate: dict[str, Any],
        t0: float,
    ) -> dict[str, Any]:
        return build_blocked_result(self.employee_id, pack, task, handler_list, gate, t0)

    def _cognition_failed_result(
        self,
        pack: dict[str, Any],
        task: str,
        handler_list: list[str],
        reasoning: dict[str, Any],
        t0: float,
    ) -> dict[str, Any]:
        return build_cognition_failed_result(
            self.employee_id, pack, task, handler_list, reasoning, t0
        )


def restore_xiaox_employee_gate(
    employee_id: str,
    original_runtime_context: dict[str, Any],
    *,
    input_data: dict[str, Any] | None = None,
) -> tuple[list[str], Callable[[str, str, dict[str, Any]], dict[str, Any]]]:
    """Rebuild a gate only from the original host-owned employee binding.

    The caller must provide persisted context/input, never the resume body's
    fields. A changed pack or tool schema requires a new authorization; this
    helper cannot silently widen an existing run's permissions.
    """
    from app.application.employee_runtime.agent_runner import _xiaox_employee_tool_scope
    from app.mod_sdk.product_plane import employee_execution_block_reason

    if not employee_id or original_runtime_context.get("employee_id") != employee_id:
        raise ValueError("原员工运行绑定不一致")
    expected = original_runtime_context.get("_employee_gate_contract")
    if not isinstance(expected, str) or not expected:
        raise ValueError("原员工工具授权契约缺失，不能恢复")
    pack = company_duty_pack(employee_id, original_runtime_context) or load_employee_pack_from_disk(
        employee_id
    )
    manifest = pack.get("manifest") or {}
    if employee_execution_block_reason(employee_id, manifest, original_runtime_context):
        raise ValueError("原员工当前不可执行")
    if skill_id := original_runtime_context.get("_management_skill_id"):
        from app.application.employee_runtime.management_skills import load_management_skill

        manifest, _ = load_management_skill(employee_id, pack, skill_id, original_runtime_context)
    config = parse_employee_config_v2(manifest)
    employee = EmployeeAgent(employee_id)
    # A reply-only run froze an empty capability set. Restoring the pack's full
    # catalog here would grant actions that the original run never possessed.
    tools = (
        []
        if _employee_gate_contract(manifest, config, []) == expected
        else employee._build_agent_tools(manifest, config, original_runtime_context)
    )
    if _employee_gate_contract(manifest, config, tools) != expected:
        raise ValueError("原员工配置或工具授权契约已变化，不能恢复")
    workspace = original_runtime_context.get("workspace_root")
    if workspace is not None and not isinstance(workspace, str):
        raise ValueError("原员工工作空间绑定无效")
    gate = employee._build_agent_gate(manifest, config, workspace, original_runtime_context)
    if gate is None:
        raise ValueError("原员工工具授权门未恢复")
    from app.infrastructure.xiaox.hierarchy_tools import narrow_hierarchy_actions

    actions, check = _xiaox_employee_tool_scope(tools, gate)
    narrowed, restricted, _ = narrow_hierarchy_actions(original_runtime_context, actions, check)
    assert narrowed is not None and restricted is not None
    return narrowed, restricted


__all__ = ["EmployeeAgent", "restore_xiaox_employee_gate"]
