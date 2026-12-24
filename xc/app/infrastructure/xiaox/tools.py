"""Thin MCP-to-business-task bridge using the authoritative tool contracts.

The server creates operation identities, restores the bound principal per call,
and returns existing durable receipts. No model-supplied flag grants approval.
"""

from __future__ import annotations

import copy
import json
import logging
import re
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from typing import TYPE_CHECKING, Any

from app.application.agent_orchestrator import tool_spec
from app.application.agent_orchestrator.orchestrator import AgentOrchestrator
from app.application.agent_orchestrator.run_models import utc_now_iso
from app.application.agent_orchestrator.tool_permission import actor_tool_denial
from app.application.agent_orchestrator.tool_spec import (
    ToolActionSpecV2,
    get_tool_action_spec,
    validate_tool_call,
)
from app.application.agent_orchestrator.unified_task import create_unified_task
from app.application.capability_catalog import capability_contract, capability_search_scores
from app.domain.office_draft import DRAFT, OFFICE_ACTION, draft_action, draft_proposal
from app.domain.task_lifecycle.agent_runtime_contract import goal_answers
from app.domain.workbook_write_contract import (
    WORKBOOK_READER,
    WORKBOOK_WRITE_REVIEW,
    WORKBOOK_WRITER,
)
from app.infrastructure.xiaox.binding import (
    XiaoxBinding,
    XiaoxBindingError,
    XiaoxBindingStore,
    canonical_digest,
)
from app.infrastructure.xiaox.receipts import read_call_receipt
from app.infrastructure.xiaox.tool_names import XIAOX_TOOL_NAMES
from app.infrastructure.xiaox.tool_schemas import (
    WORD_DRAFT_HINT,
    action_schema_violation,
    host_read_eligible,
    inline_contract_supported,
    project_task_tool_definitions,
    read_batches,
)
from app.infrastructure.xiaox.tool_schemas import mcp_tool_definitions as mcp_tool_definitions
from app.infrastructure.xiaox.tool_schemas import schema_violation as schema_violation
from app.utils.operational_errors import (
    BOUNDARY_ERRORS,
    INFRA_TRANSIENT,
    RECOVERABLE_ERRORS,
    operational_failure_category,
)

if TYPE_CHECKING:
    from mcp.types import Tool

_EMPLOYEE_DISPATCH_HINT = (
    '原单已指定员工和技能，无需重选。完成评估和必要计划后按原权限审批，执行时只用 '
    '{"tool_id":"employee","action":"execute","params":{"employee_call":"original"}}，已登记计划须带 goal_node_id。'
)
_CONTROL_TOOLS = frozenset({"conversation", "clarify"})
logger = logging.getLogger(__name__)
_STATIC_TOOL_DEFINITIONS: list[Tool] | None = None


def _static_tool_definitions() -> list[Tool]:
    """Cache protocol envelopes, not a duplicate business capability catalog."""
    global _STATIC_TOOL_DEFINITIONS

    if _STATIC_TOOL_DEFINITIONS is None:
        _STATIC_TOOL_DEFINITIONS = mcp_tool_definitions()
    return _STATIC_TOOL_DEFINITIONS


_NAVIGATION_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,79}")
_NAVIGATION_LABEL = re.compile(r"[\w ·&/()（）【】、，+\-]{1,80}")
_NUMERIC_INT = re.compile(r"-?\d+")
_NUMERIC_FLOAT = re.compile(r"-?(?:\d+\.\d*|\d*\.\d+|\d+)")


def _schema_scalar_type(schema: dict[str, Any], value: Any) -> str | None:
    declared = schema.get("type")
    if isinstance(declared, str):
        return declared
    if isinstance(declared, list):
        if isinstance(value, str) and "string" in declared:
            return "string"
        for candidate in ("integer", "number", "object", "array", "string", "boolean"):
            if candidate in declared:
                return candidate
    return None


def _schema_object_properties(schema: dict[str, Any]) -> dict[str, Any]:
    properties: dict[str, Any] = {}
    declared = schema.get("properties")
    if isinstance(declared, dict):
        properties.update(declared)
    for combinator in ("allOf", "anyOf", "oneOf"):
        branches = schema.get(combinator)
        if isinstance(branches, list):
            for branch in branches:
                if isinstance(branch, dict):
                    properties.update(_schema_object_properties(branch))
    return properties


def _schema_array_items(schema: dict[str, Any]) -> Any:
    if "items" in schema:
        return schema["items"]
    for combinator in ("allOf", "anyOf", "oneOf"):
        branches = schema.get(combinator)
        if isinstance(branches, list):
            for branch in branches:
                if isinstance(branch, dict) and "items" in branch:
                    return branch["items"]
    return None


def _desktop_keys(step):
    if not isinstance(step, dict) or step.get("action") != "press":
        return step
    keys = step.get("keys")
    if isinstance(keys, list) and len(keys) == 1:
        keys = keys[0]
    if not isinstance(keys, str):
        return step
    return dict(step, keys=[key.strip().lower() for key in keys.split("+")] if keys != "+" else ["+"])


def coerce_schema_scalars(schema: Any, value: Any) -> Any:
    """按 schema 声明的 integer/number 规范化纯数字字符串。

    模型偶尔把数字字段写成字符串（如 ``"limit": "20"``）。契约其余部分仍然从严，
    只把绑定到 integer/number 的纯数字字符串转回数字，避免这种字面漂移让整次
    调用以 ``schema_validation_failed`` 失败。
    """
    if not isinstance(schema, dict):
        return value
    declared = _schema_scalar_type(schema, value)
    if isinstance(value, dict) and declared in (None, "object"):
        properties = _schema_object_properties(schema)
        return {
            key: coerce_schema_scalars(properties[key], item) if key in properties else item
            for key, item in value.items()
        }
    if isinstance(value, list) and declared in (None, "array"):
        items = _schema_array_items(schema)
        return [coerce_schema_scalars(items, item) for item in value] if items else value
    if isinstance(value, str):
        text = value.strip()
        if declared == "integer" and _NUMERIC_INT.fullmatch(text):
            return int(text)
        if declared == "number" and _NUMERIC_FLOAT.fullmatch(text):
            return float(text)
    return value


def desktop_navigation_items(value: object) -> list[dict[str, Any]]:
    """Bound display metadata from this renderer turn before saving the run."""
    items: dict[str, dict[str, Any]] = {}
    for row in value[:128] if isinstance(value, list) else ():
        if not isinstance(row, dict) or row.keys() != {"id", "label", "kind", "breadcrumb"}:
            continue
        key, label, kind, parents = (row[k] for k in ("id", "label", "kind", "breadcrumb"))
        if not isinstance(key, str) or not _NAVIGATION_ID.fullmatch(key) or key in items:
            continue
        if kind not in ("page", "user_action") or not isinstance(parents, list) or len(parents) > 6:
            continue
        if all(
            isinstance(s, str) and s.strip() and _NAVIGATION_LABEL.fullmatch(s) and "//" not in s
            for s in [label, *parents]
        ):
            items[key] = {"id": key, "kind": kind, "label": label, "breadcrumb": parents.copy()}
    return list(items.values())


# These contracts use run_id to select an existing business object. The host's
# current execution identity remains exclusively in the bound runtime context.
_BUSINESS_RUN_TARGETS = frozenset(
    {("elt_import", "preview"), ("elt_import", "execute"), ("enterprise_cognition", "evaluate")}
)
_AUTHORITY_KEYS = frozenset({
    "tenant_id", "user_id", "actor_id", "local_user_id", "mod_id", "active_mod_id",
    "approved", "human_approved", "approved_by", "approved_step_id", "auto_approve", "skip_approval",
    "approval_id", "approval_grant", "approval_request_id", "approval_receipt",
    "permissions", "permission", "runtime_context", "employee_tool_allowlist", "system_prompt",
    "tool_schema_digest", "idempotency_key", "business_action_id", "call_id", "tool_call_id",
    "step_id", "node_id", "task_id", "parent_run_id", "run_id",
})


def _before_dispatch(code, reason):
    error = XiaoxBindingError(code, reason)
    error.before_dispatch = True
    return error


def _original_batches(binding):
    from app.domain.task_lifecycle.runtime_receipts import catalog_batches

    metadata = binding.run.metadata
    goal = metadata.get("runtime_goal_contract")
    if not goal or metadata.get("runtime_hierarchy"):
        return {}
    batches = catalog_batches(goal)[1]
    return {} if batches and goal_answers(binding.run) else batches


def _catalog_view(binding, arguments, receipt):
    """Summarize a complete roster for MCP only. task_evidence still reads the original."""
    from app.domain.task_lifecycle.runtime_receipts import catalog_summary

    goal = binding.run.metadata.get("runtime_goal_contract") or {}
    calls = receipt.get("tool_calls") or []
    if (not isinstance(calls, list) or len(calls) != 1 or not isinstance(calls[0], dict)
            or not receipt.get("call_id") or receipt.get("status") != "completed"
            or receipt.get("success") is not True or receipt.get("verified") is not True
            or receipt.get("reconciliation_required") or receipt.get("pending_approval")
            or receipt.get("needs_user_input") or goal_answers(binding.run)):
        return receipt
    call = calls[0]
    metadata, verification, manifest = call.get("metadata"), receipt.get("verification"), receipt.get("result_manifest")
    if not all(isinstance(value, dict) for value in (metadata, verification, manifest)):
        return receipt
    check = metadata.get("verification_contract")
    if (not isinstance(check, dict) or check.get("read_only") is not True
            or verification.get("status") != "verified" or manifest.get("complete") is not True
            or not (summary := catalog_summary(goal, arguments, call))):
        return receipt
    # Only the model view is reduced. Do not echo names via params, manifest or step evidence.
    view = {k: receipt[k] for k in (
        "call_id", "run_id", "task_id", "status", "success", "verified", "ai_cost_units_total",
        "needs_user_input", "pending_approval", "reconciliation_required",
    ) if k in receipt}
    view["verification"] = {k: verification[k] for k in (
        "protocol", "status", "accepted", "independently_verified_steps", "contract_only_steps"
    ) if k in verification}
    public = {k: call[k] for k in ("call_id", "tool_id", "action", "status", "cost_units") if k in call}
    return {**view, "tool_calls": [{**public, "output": summary}]}


class XiaoxToolBridge:
    def __init__(
        self,
        store: XiaoxBindingStore,
        orchestrator: AgentOrchestrator | None = None,
        *,
        gate: Callable[[str, str, dict[str, Any]], dict[str, Any]] | None = None,
        run_id: str | None = None,
    ) -> None:
        self.store = store
        self.orchestrator = orchestrator or AgentOrchestrator(repository=store.repository)
        self.gate = gate
        self.run_id = run_id
        # Ephemeral original gateway grant; never serialized in run metadata.
        self.plan_review_config: Any | None = None

    @staticmethod
    def _contract_key(spec: ToolActionSpecV2) -> str:
        return canonical_digest([spec.tool_id, spec.action])

    @staticmethod
    def _published_entries(metadata: dict[str, Any], field: str = "entries") -> dict[str, str]:
        snapshot = metadata.get("published_contracts")
        if not isinstance(snapshot, dict) or snapshot.get("generation") != metadata["generation"]:
            return {}
        entries = snapshot.get(field)
        if not isinstance(entries, dict):
            return {}
        return {k: v for k, v in entries.items() if isinstance(k, str) and isinstance(v, str)}

    def _remember_contracts(
        self, binding: XiaoxBinding, specs: list[ToolActionSpecV2], *, task_projection: bool = False,
    ) -> None:
        if not specs and not task_projection:
            return
        generation = binding.generation
        published, projected = {}, {}
        for spec in specs:
            key = self._contract_key(spec)
            published[key] = spec.schema_digest
            if task_projection and host_read_eligible(spec):
                projected[key] = spec.schema_digest

        def remember(_run: Any, metadata: dict[str, Any]) -> None:
            # Publication evidence is not an authorization grant.
            entries = self._published_entries(metadata)
            for key, digest in published.items():
                entries.pop(key, None)
                entries[key] = digest
            while len(entries) > 512:
                entries.pop(next(iter(entries)))
            reads = projected if task_projection else self._published_entries(metadata, "read_entries")
            metadata["published_contracts"] = {
                "generation": generation, "entries": entries,
                "read_entries": {k: v for k, v in reads.items() if entries.get(k) == v},
            }

        self.store.update(binding.run_id, remember, generation=generation, skip_unchanged=True)

    def _published_digest(
        self, binding: XiaoxBinding, spec: ToolActionSpecV2, args: dict[str, Any]
    ) -> str | None:
        goal_node_id = args.get("goal_node_id")
        if isinstance(goal_node_id, str) and goal_node_id:
            hierarchy = binding.run.metadata.get("runtime_hierarchy") or {}
            node = (hierarchy.get("nodes") or {}).get(goal_node_id) or {}
            capability = node.get("capability") or {}
            digest = capability.get("schema_digest")
            if digest:
                return digest if isinstance(digest, str) else None
        # Always resolve live authority and compare the current digest before execution.
        return self._published_entries(binding.run.metadata["xiaox_runtime"]).get(self._contract_key(spec))

    @staticmethod
    def _host_call_id(
        binding: XiaoxBinding, spec: ToolActionSpecV2, params: dict[str, Any], goal_node_id: str
    ) -> str:
        prefix = "read_" if host_read_eligible(spec) else "action_"
        return prefix + canonical_digest([
            binding.run_id, spec.tool_id, spec.action, params, goal_node_id,
        ])[:48]

    def _check_gate(self, binding: XiaoxBinding, spec: ToolActionSpecV2, params: dict) -> None:
        from app.application.agent_orchestrator.subtask_contracts import check_subtask_execution
        from app.domain.task_lifecycle.subtask_contract import SubtaskContractError

        if "management_dispatch_sha256" in binding.run.metadata and (
            (spec.tool_id, spec.action) != ("employee", "execute")
            or canonical_digest(params) != binding.run.metadata["management_dispatch_sha256"]
        ):
            raise XiaoxBindingError(
                "management_dispatch_changed", "员工、技能或业务输入已偏离原派工"
            )
        try:
            check_subtask_execution(
                binding.run, self.store.repository.get, action=f"{spec.tool_id}.{spec.action}"
            )
        except SubtaskContractError as exc:
            raise XiaoxBindingError(exc.code, str(exc)) from exc
        from app.application.enterprise_cognition.execution import validate_goal_action
        from app.application.enterprise_cognition.goals import GoalBindingError

        try:
            validate_goal_action(
                binding.context,
                spec.tool_id,
                spec.action,
                params,
                read_only=spec.is_read_only_call(params),
            )
        except GoalBindingError as exc:
            raise XiaoxBindingError("goal_scope_denied", str(exc)) from exc
        if self.gate is None:
            if (binding.run.metadata["xiaox_runtime"].get("runtime_config") or {}).get("gate_required"):
                raise XiaoxBindingError("gate_required", "原员工工作空间授权必须恢复后才能执行")
            return
        from app.utils.operational_errors import RECOVERABLE_ERRORS

        try:
            verdict = self.gate(spec.tool_id, spec.action, copy.deepcopy(params))
        except RECOVERABLE_ERRORS as exc:
            raise XiaoxBindingError("gate_denied", "员工工具授权检查失败，未执行") from exc
        if not isinstance(verdict, dict) or verdict.get("ok") is not True:
            reason = (
                str(verdict.get("reason") or "员工工具授权拒绝")
                if isinstance(verdict, dict)
                else "员工工具授权结果无效"
            )
            raise XiaoxBindingError("gate_denied", reason)

    @staticmethod
    def _allowed(
        spec: ToolActionSpecV2,
        binding: XiaoxBinding,
        params=None,
        resolved_actor: Any | None = None,
    ) -> bool:
        if spec.tool_id in _CONTROL_TOOLS:
            return False
        if (spec.tool_id, spec.action) == ("conversation_history", "read_attachment"):
            from app.application.agent_runtime.conversation_attachments import (
                recalled_conversation_uploads,
            )

            goal = binding.run.metadata.get("runtime_goal_contract") or {}
            request = goal.get("request") or {}
            if not any(
                item.get("source") == "owned_elt_upload" for item in request.get("attachments", [])
            ) and not recalled_conversation_uploads(request):
                return False
        if spec.tool_id == "aiopen":
            from app.application.aiopen.agent_bridge import supports_aiopen_step

            if not supports_aiopen_step(spec.action):
                return False
        allowlist = binding.run.metadata["xiaox_runtime"].get("allowed_actions")
        if allowlist is not None and f"{spec.tool_id}.{spec.action}" not in allowlist:
            return False
        check_params = params or {}
        context = binding.context
        event = context.get("_employee_event_binding")
        if params is None and (spec.tool_id, spec.action) == ("employee", "execute") and isinstance(event, dict):
            check_params = {"employee_id": event.get("employee_id")}
        if (spec.tool_id, spec.action) == ("employee", "execute") and params is not None:
            employees = spec.input_schema.get("properties", {}).get("employee_id", {}).get("enum")
            if employees is not None and params.get("employee_id") not in employees:
                return False
        if (spec.tool_id, spec.action) == ("business_db", "read"):
            # The catalog already projected the authorized entity enum. Discovery
            # and describe have no entity parameter; do not recheck a fictitious
            # generic permission in place of the actual entity permissions.
            entities = spec.input_schema.get("properties", {}).get("entity", {}).get("enum", [])
            if "entity" in check_params:
                if check_params["entity"] not in entities:
                    return False
            elif entities:
                check_params = {**check_params, "entity": entities[0]}
            else:
                return False
        return (
            actor_tool_denial(
                spec.tool_id, spec.action, context, check_params,
                resolved_actor=resolved_actor, resolved_spec=spec,
            )
            is None
        )

    @contextmanager
    def _scope(self, token: str) -> Iterator[XiaoxBinding]:
        with self.store.scope(token, "mcp") as binding:
            if self.run_id is not None and binding.run_id != self.run_id:
                raise XiaoxBindingError("scope_conflict", "运行凭据不属于此工具入口")
            yield binding

    @classmethod
    def visible_actions(
        cls,
        binding: XiaoxBinding,
        words: list[str],
        resolved_actor: Any | None = None,
        *,
        candidate_limit: int | None = None,
        inline_only: bool = False,
        preferred_actions: set[str] | None = None,
        exact_lookup: bool = False,
    ) -> Iterator[ToolActionSpecV2]:
        from app.application.capability_catalog import (
            authorized_tool_specs,
            capability_history_rates,
        )
        from app.infrastructure.auth.agent_mod_scope import AgentModAuthorizationError

        allowed_actions = binding.metadata.get("allowed_actions")
        preferred_actions = preferred_actions or set()
        candidates = None
        scores: dict[str, int] = {}
        if allowed_actions is not None or words or preferred_actions:
            # Filter static text first. Every candidate still passes live projection.
            allowed = set(allowed_actions) if allowed_actions is not None else None
            registry = tool_spec.build_tool_specs_v2()
            query = " ".join(words)
            # Resolve exact identities before scope filtering to avoid substituting other actions.
            exact_key = None
            if exact_lookup:
                exact_key = next((key for key in registry if ".".join(key) == query), None)
            candidates = {
                key: spec for key, spec in registry.items()
                if (exact_key is None or key == exact_key)
                and (allowed is None or ".".join(key) in allowed)
                and (not inline_only or inline_contract_supported(spec))
            }
            if words:
                scores = capability_search_scores(
                    query,
                    ((".".join(k), s.description, s.owner_mod_id or "") for k, s in candidates.items()),
                )
                # Resolve omitted subjects only for the initial read projection.
                # Earlier messages never rank writes or change an explicit search.
                history = binding.run.metadata.get("_xiaox_history")
                if inline_only and not binding.run.metadata.get("runtime_hierarchy") and isinstance(history, list):
                    prior = " ".join(
                        str(turn.get("content") or "")[:80] for turn in reversed(history[-16:])
                        if isinstance(turn, dict) and turn.get("role") == "user"
                    )[:200]
                    if prior:
                        hints = capability_search_scores(prior, (
                            (".".join(k), s.description, s.owner_mod_id or "")
                            for k, s in candidates.items() if host_read_eligible(s)
                        ))
                        for key, weight in hints.items():
                            if weight > 0 and not scores.get(key):
                                scores[key] = 1
                candidates = {
                    key: spec for key, spec in candidates.items()
                    if scores.get(".".join(key), 0) > 0 or ".".join(key) in preferred_actions
                }
            if not candidates:
                return

        history = capability_history_rates(
            binding.context, {identity for identity, score in scores.items() if score > 0}
        ) if words else {}

        def rank(item):
            key = item[0]
            identity = ".".join(key)
            preferred = identity in preferred_actions
            return not preferred, -scores.get(identity, 0), -history.get(identity, 0.5), key

        if candidate_limit is not None and candidate_limit <= 0:
            return
        batches: Iterator[dict[tuple[str, str], ToolActionSpecV2] | None]
        if candidates is not None and candidate_limit is not None:
            ordered = sorted(candidates.items(), key=rank)
            batches = (
                dict(ordered[index:index + candidate_limit])
                for index in range(0, len(ordered), candidate_limit)
            )
        else:
            batches = iter((candidates,))
        def within_scope(spec, actor):
            return (not inline_only or inline_contract_supported(spec)) and cls._allowed(
                spec, binding, resolved_actor=actor if resolved_actor is None else resolved_actor
            )

        remaining = candidate_limit
        try:
            for batch in batches:
                specs = authorized_tool_specs(
                    binding.context, include_aiopen=True, specs=batch,
                    raise_on_unavailable=True, within_scope=within_scope,
                )
                visible = sorted(specs.items(), key=rank)
                yield from (spec for _, spec in visible[:remaining])
                if remaining is not None:
                    remaining -= len(visible)
                    if remaining <= 0:
                        return
        except AgentModAuthorizationError as exc:
            raise XiaoxBindingError("permission_denied", "当前登录授权已失效") from exc
        except RECOVERABLE_ERRORS as exc:
            raise XiaoxBindingError("capability_catalog_unavailable", "能力目录暂不可读，请稍后重新查询") from exc

    @classmethod
    def _task_specs(cls, binding: XiaoxBinding, batches=()) -> list[ToolActionSpecV2]:
        query = str(binding.run.message or "").strip()[:200]
        if not query:
            return []
        words = query.split()
        # Prefer the original hierarchy's ready leaf contracts rather than
        # repeatedly exposing only tools for the initial user message.
        # This is a presentation hint; authorization and plan admission remain
        # mandatory, and the full catalog remains reachable through search.
        from app.domain.task_lifecycle.hierarchy import HierarchyError, hierarchy_snapshot

        preferred = {f"{tool}.query" for tool in batches}
        plan = binding.run.metadata.get("runtime_hierarchy")
        actor = binding.context.get("_actor_authorization") or {}
        if not plan and (actor.get("market_authorization") or {}).get("account_kind") == "admin":
            # These are ranking hints only. visible_actions still resolves the live actor,
            # allowed actions, tenant and schema independently for every projection.
            from app.application.desktop_consent import permits_admin_action

            if permits_admin_action(actor, "computer_status"):
                preferred.update(("desktop_automation.computer_status", "desktop_automation.computer_observe",
                                  "desktop_automation.computer_execute"))
            preferred.update(("market.overview", "delivery.overview", "enterprise_cognition.query", ".".join(OFFICE_ACTION)))
        if plan:
            try:
                snapshot = hierarchy_snapshot(plan, binding.metadata.get("calls", {}))
                for node_id in snapshot["ready_node_ids"]:
                    capability = snapshot["nodes"][node_id].get("capability") or {}
                    if capability.get("tool_id") and capability.get("action"):
                        preferred.add(f'{capability["tool_id"]}.{capability["action"]}')
            except HierarchyError:
                # A malformed plan cannot grant visibility or prevent discovery.
                pass
        return list(cls.visible_actions(
            binding, words, candidate_limit=8, inline_only=True, preferred_actions=preferred,
        ))

    def _discover_employees(
        self, binding: XiaoxBinding, query: str,
    ) -> tuple[list[dict[str, Any]], ToolActionSpecV2 | None]:
        """Find installed staff through the existing catalog and bound run scope."""
        from app.application.capability_catalog import (
            available_employees,
            rank_available_employees,
        )

        allowed = binding.metadata.get("allowed_actions")
        if allowed is not None and not {"employee.list", "employee.execute"} <= set(allowed):
            return [], None
        try:
            self.authorized_action_spec(
                binding, {"tool_id": "employee", "action": "list"}, describe=True,
            )
            execute = self.authorized_action_spec(
                binding, {"tool_id": "employee", "action": "execute"}, describe=True,
            )
        except XiaoxBindingError as exc:
            if exc.code in {"permission_denied", "capability_not_found"}:
                return [], None
            raise
        employees = [
            row for row in available_employees(binding.context)
            if self._allowed(execute, binding, {"employee_id": row["employee_id"]})
        ]
        matches = rank_available_employees(query, employees)
        return matches, execute if matches else None

    @staticmethod
    def _original_employee_call(binding: XiaoxBinding) -> dict[str, Any] | None:
        """Only a host-sealed dispatch may reference its own immutable input."""
        meta = binding.run.metadata
        if not meta.get("management_dispatch_sha256") or meta["xiaox_runtime"].get("allowed_actions") != ["employee.execute"]:
            return None
        source = meta.get("_xiaox_input_data")
        call = source.get("employee_call") if isinstance(source, dict) else None
        if not isinstance(call, dict) or canonical_digest(call) != meta["management_dispatch_sha256"]:
            return None
        return copy.deepcopy(call)

    def list_tool_definitions(self, token: str) -> list[Tool]:
        with self._scope(token) as binding:
            definitions = _static_tool_definitions()
            original = self._original_employee_call(binding)
            if original is not None:
                try:
                    spec = self.authorized_action_spec(
                        binding, {"tool_id": "employee", "action": "execute", "params": original}
                    )
                except XiaoxBindingError as exc:
                    if exc.code not in {"permission_denied", "capability_catalog_unavailable", "capability_not_found"}:
                        raise
                else:
                    self._remember_contracts(binding, [spec], task_projection=True)
                    tools = project_task_tool_definitions(definitions, [])
                    action = next(tool for tool in tools if tool.name == "execute_action")
                    action.description = (
                        _EMPLOYEE_DISPATCH_HINT + "如评估为 plan_graph，先 task_plan_read，再 task_plan_revise。"
                        '原单派工节点用 kind="atomic"，capability 只填 '
                        f'{{"tool_id":"employee","action":"execute","schema_digest":"{spec.schema_digest}"}}。'
                    )
                    action.input_schema["properties"].update({
                        "tool_id": {"type": "string", "const": "employee"},
                        "action": {"type": "string", "const": "execute"},
                        "params": {"type": "object", "const": {"employee_call": "original"}},
                    })
                    return tools
            batches = _original_batches(binding)
            try:
                selected = self._task_specs(binding, batches)
            except XiaoxBindingError as exc:
                if exc.code not in {"permission_denied", "capability_catalog_unavailable"}:
                    raise
                selected = []
            selected = [spec for spec in selected if inline_contract_supported(spec)][:8]
            self._remember_contracts(binding, selected, task_projection=True)
            return project_task_tool_definitions(definitions, selected, batches=batches)

    def _prepare_host_read(
        self, binding: XiaoxBinding, arguments: dict[str, Any],
    ) -> dict[str, Any]:
        params = self.action_parameters(arguments, host_read=True)
        # The public metadata snapshot deep-copies every past receipt. Read only
        # the two publication maps from this invocation's freshly admitted run.
        runtime = binding.run.metadata["xiaox_runtime"]
        reads = self._published_entries(runtime, "read_entries")
        tool, action = arguments.get("tool_id"), arguments.get("action")
        key = canonical_digest([tool, action])
        # Only collapse an echoed action for a projected read. Registered dotted IDs win.
        if key not in reads and isinstance(tool, str) and isinstance(action, str) and action:
            base = tool.removesuffix(f".{action}")
            candidate = canonical_digest([base, action])
            if base and candidate in reads and not tool_spec.build_tool_specs_v2(tool_id=tool):
                arguments = {**arguments, "tool_id": base}
                key = candidate
        digest = reads.get(key)
        if not digest:
            raise XiaoxBindingError("capability_not_projected", "本轮未暴露此只读契约，请检索当前授权能力")
        batches = None
        if "original_batch" in params:
            batches = _original_batches(binding)
            pages = batches.get(arguments["tool_id"], []) if action == "query" else []
            index = params["original_batch"]
            if len(params) != 1 or type(index) is not int or not 1 <= index <= len(pages):
                raise _before_dispatch("invalid_arguments", "原名单批号无效或夹带了其他参数")
            # Identity, validation and the child ledger must all use the same explicit array.
            params = pages[index - 1]
            arguments = {**arguments, "params": params}
        spec = self.authorized_action_spec(binding, arguments, describe=True)
        if (
            not host_read_eligible(spec)
            or self._published_entries(runtime).get(key) != digest
            or spec.schema_digest != digest
            or (batches and not read_batches(spec, batches))
        ):
            raise XiaoxBindingError("schema_changed", "只读契约已变化，请重新检索当前授权能力")
        params = coerce_schema_scalars(spec.input_schema, params)
        if (spec.tool_id, spec.action) == ("delivery", "overview") and isinstance(params.get("sections"), list):
            # Normalize the display alias before both the read identity and schema validation.
            params["sections"] = ["trial" if key == "experience" else key for key in params["sections"]]
        result = {**arguments, "params": params}
        if result.get("schema_digest") is None:
            result["schema_digest"] = digest
        if result.get("call_id") is None:
            # A lost response or repeated alias can recover the same durable read.
            # Explicit new call_id is supported when the user needs fresh facts.
            result["call_id"] = self._host_call_id(binding, spec, params, result.get("goal_node_id", ""))
        return result

    def _guide_discovered_read(self, binding: XiaoxBinding, args: dict, result: dict) -> None:
        """An unprojected read stays rejected. Only suggest a published, live read-only call."""
        identity = [args.get("tool_id"), args.get("action")]
        digest = self._published_entries(binding.run.metadata["xiaox_runtime"]).get(canonical_digest(identity))
        if not digest or args.get("schema_digest", digest) != digest:
            return
        try:
            spec = self.authorized_action_spec(binding, args, describe=True)
        except XiaoxBindingError:
            return
        if not host_read_eligible(spec) or digest != spec.schema_digest:
            return
        params = coerce_schema_scalars(spec.input_schema, args["params"])
        if action_schema_violation(spec, params):
            return
        result.update(
            message="已找到只读契约。不要重复搜索或使用 execute_read，按 next_call 调用 execute_action。",
            next_call={"name": "execute_action", "arguments": {**args, "params": params, "schema_digest": digest}},
        )

    def reject_invalid_schema(
        self, token: str, name: str, result: dict[str, Any]
    ) -> dict[str, Any]:
        """Count protocol-level rejections without dispatching or recording raw inputs."""
        try:
            with self._scope(token) as binding:
                generation = binding.generation
                self.store.admit_tool_invocation(
                    binding.run_id, name, {}, generation=generation
                )
                self.store.observe_tool_result(
                    binding.run_id, name, {}, result, generation=generation
                )
        except XiaoxBindingError as exc:
            exc.before_dispatch = True
            raise
        return result

    def invoke(self, token: str, name: str, arguments: dict[str, Any], *, model_view=False) -> dict[str, Any]:
        if not isinstance(arguments, dict):
            raise XiaoxBindingError("invalid_arguments", "工具参数必须是对象")
        try:
            size = len(json.dumps(arguments, ensure_ascii=False, allow_nan=False).encode())
        except (TypeError, ValueError, RecursionError) as exc:
            raise XiaoxBindingError("invalid_arguments", "工具参数必须是有效的 JSON 对象") from exc
        if size > 256_000:
            raise XiaoxBindingError("invalid_arguments", "业务参数过大，请使用已归档文件引用")
        from app.application.agent_runtime.verification_budget import time_decode_scope
        from app.domain.task_lifecycle.subtask_contract import schema_check_scope

        arguments = dict(arguments)
        with time_decode_scope(), self._scope(token) as binding, schema_check_scope():
            if name not in XIAOX_TOOL_NAMES:
                raise _before_dispatch(
                    "unknown_tool", "工具不属于当前运行接口；已提交动作请通过原 call_id 读取 task_evidence，不得重复执行。"
                )
            target = arguments.get("tool_id"), arguments.get("action")
            params = arguments.get("params")
            if (name == "execute_action" and target == ("employee", "execute")
                    and isinstance(params, dict) and "employee_call" in params):
                original = self._original_employee_call(binding)
                if original is None or params != {"employee_call": "original"}:
                    raise _before_dispatch("management_dispatch_changed", "原派工引用无效或夹带了其他参数")
                # Expand before policy, validation, idempotency and receipt accounting.
                arguments["params"] = original
            if name in {"execute_action", "execute_read"} and isinstance(arguments.get("params"), dict):
                params = self.action_parameters(arguments, host_read=name == "execute_read")
                if target == ("desktop_automation", "computer_observe"):
                    from app.application.desktop_consent import local_input_session

                    if local_input_session(binding.run):
                        # A live observation is read-only but not cacheable. Use the regular
                        # action path with its published digest, live scope and approval checks.
                        name = "execute_action"
                        if not params:
                            arguments["params"] = {"include_controls": True}
                        # Each verified input changes the screen. Re-observing it
                        # must not replay a snapshot from before that input.
                        from app.application.agent_runtime.task_complexity import stale_desktop_read

                        calls = (binding.metadata.get("calls") or {}).values()
                        changes = [
                            call for call in calls
                            if call.get("generation") == binding.generation
                            and call.get("tool_id") == "desktop_automation"
                            and (stale_desktop_read(call.get("receipt") or {}) or (
                                call.get("action") == "computer_execute" and call.get("state") == "completed"
                                and (call.get("receipt") or {}).get("execution_receipt_verified") is True
                                and not call["receipt"].get("reconciliation_required")
                            ))
                        ]
                        if changes:
                            last = max(changes, key=lambda call: call.get("created_at", ""))
                            arguments.setdefault("call_id", "observe_" + canonical_digest([
                                last["child_run_id"], arguments["params"], arguments.get("goal_node_id"),
                            ])[:48])
            # Receipt reads and user input remain available during handoff.
            # Resume the original prepared proposal before admitting new work.
            if name in {"execute_action", "execute_read", "task_plan_read", "task_plan_revise"}:
                from app.infrastructure.xiaox.plan_migrations import resume_pending_plan_migration

                binding = resume_pending_plan_migration(self, binding)
            binding = self.store.admit_tool_invocation(
                binding.run_id, name, arguments, generation=binding.generation
            )

            def observe(tool, result):
                self.store.observe_tool_result(
                    binding.run_id, tool, arguments, result, generation=binding.generation
                )

            # Preserve the original envelope before normalizing its action name.
            host_read = name == "execute_read"
            if host_read:
                name = "execute_action"
                try:
                    arguments = self._prepare_host_read(binding, arguments)
                except XiaoxBindingError as exc:
                    # No business child has been claimed or dispatched here.
                    if exc.code not in {
                        "capability_not_found", "capability_not_projected",
                        "permission_denied", "capability_catalog_unavailable", "schema_changed",
                    }:
                        raise
                    result = {
                        "success": False,
                        "verified": False,
                        "status": "not_started",
                        "error_code": exc.code,
                        "message": str(exc),
                        "retryable": exc.code == "capability_catalog_unavailable",
                    }
                    if exc.code == "capability_not_projected" and "original_batch" not in arguments["params"]:
                        self._guide_discovered_read(binding, arguments, result)
                    observe("execute_read", result)
                    return result
            try:
                result = self._invoke_bound(binding, name, arguments)
            except XiaoxBindingError as exc:
                if name == "task_plan_revise":
                    logger.warning("task_plan_revise rejected run=%s code=%s", binding.run_id, exc.code)
                # Execution errors can follow dispatch. Do not infer not_started.
                if exc.before_dispatch or (
                    name in {"capability_search", "capability_describe"}
                    and exc.code in {
                        "capability_not_found", "permission_denied", "capability_catalog_unavailable",
                    }
                ):
                    observe(name, {"success": False, "status": "not_started", "error_code": exc.code})
                raise
            observe(name, result)
            from app.application.agent_runtime.task_complexity import observe_complexity

            observed = observe_complexity(self, binding, name, result)
            # Durable business results already carry their call identity from
            # _evidence. Preserve the projected read identity on validation refusals.
            if host_read and "call_id" not in observed:
                return {**observed, "call_id": arguments["call_id"]}
            if model_view and name == "execute_action" and arguments.get("tool_id") in ("products", "customers"):
                return _catalog_view(binding, arguments, observed)
            return observed

    def _contract_for_run(self, binding: XiaoxBinding, spec: ToolActionSpecV2) -> dict[str, Any]:
        contract = capability_contract(spec)
        if (spec.tool_id, spec.action) == OFFICE_ACTION:
            contract = {**contract, "description": WORD_DRAFT_HINT + (contract.get("description") or "")}
        if (spec.tool_id, spec.action) == ("employee", "execute") and self._original_employee_call(binding):
            return {**contract, "description": _EMPLOYEE_DISPATCH_HINT}
        return contract

    def _invoke_bound(
        self, binding: XiaoxBinding, name: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        if name == "assess_task":
            from app.application.agent_runtime.task_complexity import assess_task

            return assess_task(self, binding, arguments)
        if name == "capability_search":
            words = str(arguments.get("query") or "").strip().casefold()[:200].split()
            limit = arguments.get("limit", 12)
            offset = arguments.get("offset", 0)
            if type(limit) is not int or not 1 <= limit <= 30:
                raise XiaoxBindingError("invalid_arguments", "能力检索数量必须为 1 至 30")
            if type(offset) is not int or offset < 0:
                raise XiaoxBindingError("invalid_arguments", "能力检索起点必须为非负整数")
            matches = list(self.visible_actions(binding, words, exact_lookup=True))
            employees, employee_spec = self._discover_employees(binding, " ".join(words))
            end = offset + limit
            # These are display-only rows from this run's renderer. Describe and
            # _execute resolve exclusive authority from the server tool catalog.
            navigation = [
                row
                for row in desktop_navigation_items(binding.context.get("desktop_navigation"))
                if all(
                    word in " ".join([row["id"], *row["breadcrumb"], row["label"]]).casefold()
                    for word in words
                )
            ]
            page = matches[offset:end]
            published = list(page)
            if employee_spec is not None and employees[offset:end]:
                published.append(employee_spec)
            self._remember_contracts(binding, published)
            next_step = ("选中后直接用 execute_action，传 tool_id、action、params，不必再 describe。"
                         "execute_read 仅支持首层列出的只读项。" if page else "没有匹配动作，不重复相同查询。")
            if offset == 0:
                from app.application.desktop_consent import device_guidance, local_input_session

                hint = device_guidance(binding.context)
                if hint and binding.metadata.get("allowed_actions") is None:
                    entries = self._published_entries(binding.run.metadata["xiaox_runtime"])
                    if canonical_digest(["desktop_automation", "computer_observe"]) in entries:
                        next_step += (
                            "如结果与网页或应用任务无关，停止检索，调用 execute_action，"
                            'tool_id="desktop_automation",action="computer_observe",params={"include_controls":true}。'
                            "根据控件和最新 snapshot_id 决定是否调用 computer_execute。"
                        ) if local_input_session(binding.run) else hint
                    else:
                        next_step += "当前任务没有发布桌面观察能力。若确需界面操作，请检查本次登录的本机控制授权。"
            return {
                "success": True,
                "capabilities": [self._contract_for_run(binding, spec) for spec in page],
                "next_step": next_step,
                "total": len(matches),
                "next_offset": end if end < len(matches) else None,
                "employees": [
                    {
                        key: row[key]
                        for key in (
                            "employee_id", "label", "description", "allowed_actions",
                            "actions_status",
                        )
                        if key in row
                    }
                    for row in employees[offset:end]
                ],
                "employee_total": len(employees),
                "employee_next_offset": end if end < len(employees) else None,
                **(
                    {"employee_execution_contract": capability_contract(employee_spec)}
                    if employee_spec is not None and employees[offset:end] else {}
                ),
                "desktop_navigation": navigation[offset:end],
                "navigation_next_offset": end if end < len(navigation) else None,
            }
        if name == "capability_describe":
            spec = self.authorized_action_spec(binding, arguments, describe=True)
            self._remember_contracts(binding, [spec])
            return {"success": True, "capability": self._contract_for_run(binding, spec)}
        if name == "request_input":
            question = arguments.get("question")
            if not isinstance(question, str) or not question.strip() or len(question) > 4000:
                raise XiaoxBindingError("invalid_arguments", "请提供明确的待补充问题")
            self.store.update(
                binding.run_id,
                lambda run, metadata: metadata.update(
                    waiting_input={"question": question.strip(), "created_at": utc_now_iso()}
                ),
                generation=binding.generation,
            )
            return {
                "success": False,
                "needs_user_input": True,
                "status": "waiting_user",
                "question": question.strip(),
                "verified": False,
            }
        if name == "task_evidence":
            return self._evidence(binding, str(arguments.get("call_id") or ""))
        if name in {"task_plan_read", "task_plan_revise"}:
            from app.infrastructure.xiaox.hierarchy_tools import invoke_plan_tool

            return invoke_plan_tool(self, binding, name, arguments)
        if name == "task_recovery_context":
            from app.infrastructure.xiaox.plan_revisions import recovery_context

            return recovery_context(self, binding, str(arguments.get("call_id") or ""))
        if name == "revise_task_plan":
            from app.infrastructure.xiaox.plan_revisions import submit_revision

            return submit_revision(self, binding, arguments)
        if name == "evaluate_task_plans":
            from app.infrastructure.xiaox.plan_selection import evaluate_task_plans

            return evaluate_task_plans(self, binding, arguments)
        if name == "propose_task_strategies":
            from app.infrastructure.xiaox.strategy_proposals import propose_strategies

            return propose_strategies(self, binding, arguments)
        if name == "execute_action":
            from app.application.tool_execution_deadline import invocation_deadline

            # The MCP server thread predates begin_active. Restore its
            # current SQL budget instead of inheriting stale thread state
            # or accepting a model-supplied deadline field.
            runtime = binding.run.metadata["xiaox_runtime"]
            budget = (
                invocation_deadline(
                    time.monotonic()
                    + max(0.0, float(runtime["deadline_at"]) - time.time())
                )
                if runtime.get("active_started_at") is not None
                else nullcontext()
            )
            with budget:
                return self._execute(binding, arguments)
        raise XiaoxBindingError("unknown_tool", "工具不属于当前运行接口")

    @staticmethod
    def authorized_action_spec(
        binding: XiaoxBinding, args: dict[str, Any], *, describe: bool = False
    ) -> ToolActionSpecV2:
        """Resolve the same live actor contract for discovery, plan review and execution."""
        from app.application.capability_catalog import authorized_tool_specs
        from app.infrastructure.auth.agent_mod_scope import AgentModAuthorizationError

        raw_tool = str(args.get("tool_id") or args.get("identity") or "").strip()
        action = str(args.get("action") or "").strip()
        if not action and "." in raw_tool:
            raw_tool, action = (part.strip() for part in raw_tool.split(".", 1))
        try:
            spec = get_tool_action_spec(raw_tool, action)
            if spec is None:
                raise XiaoxBindingError("capability_not_found", "该能力和动作组合未注册，请重新检索")
            action_key = (spec.tool_id, spec.action)
            spec = authorized_tool_specs(
                binding.context, include_aiopen=True, specs={action_key: spec}, raise_on_unavailable=True,
            ).get(action_key)
        except AgentModAuthorizationError as exc:
            raise XiaoxBindingError("permission_denied", "当前登录授权已失效") from exc
        except RECOVERABLE_ERRORS as exc:
            if isinstance(exc, XiaoxBindingError):
                raise
            raise XiaoxBindingError("capability_catalog_unavailable", "能力目录暂不可读，请稍后重新查询") from exc
        if spec is None or not XiaoxToolBridge._allowed(spec, binding, args.get("params")):
            # Reuse the authoritative denial for an explicit requested operation;
            # no role, tenant, allowlist or projected schema is bypassed.
            tool = raw_tool
            if isinstance(args.get("params"), dict):
                denial = actor_tool_denial(tool, action, binding.context, args["params"])
                if denial:
                    raise XiaoxBindingError(
                        "permission_denied",
                        str(denial.get("reason") or denial.get("message") or "当前账号未获授权"),
                    )
            raise XiaoxBindingError("permission_denied", "当前账号或员工未获授权使用该能力")
        return spec

    def _evidence(
        self, binding: XiaoxBinding, call_id: str, *, dispatched: bool = False
    ) -> dict[str, Any]:
        binding = self.store.check_current(
            binding.run_id, generation=binding.generation, check_budget=not dispatched
        )
        call = copy.deepcopy(binding.run.metadata["xiaox_runtime"].get("calls", {}).get(call_id))
        if call is None:
            raise XiaoxBindingError("call_missing", "本次运行没有该工具调用")
        if (call.get("tool_id"), call.get("action")) != ("xcmax_workflow", "execute"):
            self.authorized_action_spec(binding, call)
        receipt = read_call_receipt(self.store, binding, call)
        saved = self.store.record_call(
            binding.run_id, call_id, child_run_id=receipt.get("run_id", ""), receipt=receipt
        )
        from app.domain.autonomy.computer_use_policy import desktop_progress
        from app.infrastructure.xiaox.receipts import call_feedback

        receipt = saved.call_snapshot(call_id)["receipt"]
        guidance = {}
        if desktop_progress(receipt):
            guidance["next_step"] = (
                "已得到当前窗口快照。结合控件和最新 snapshot_id 决定操作；同一窗口预计出现新按钮时，"
                '可传 verification={"new_button":"完整按钮名"}。'
                if call["action"] == "computer_observe" else
                "已确认原窗口出现预期按钮。重新观察当前界面，继续原目标。不能重复提交或宣称业务已完成。"
            )
        return {
            **receipt, **guidance,
            "call_id": call_id,
            "feedback": call_feedback(saved, call_id),
        }

    @staticmethod
    def action_parameters(args: dict[str, Any], *, host_read=False) -> dict[str, Any]:
        """Reject caller-supplied authority on both proposed and executable actions."""
        params = args.get("params")
        if not isinstance(params, dict):
            raise XiaoxBindingError("invalid_arguments", "业务参数必须是对象")
        if "original_batch" in params and not host_read:
            raise _before_dispatch("invalid_arguments", "原名单批号仅限本轮提供的 execute_read")
        business_run_target = (str(args.get("tool_id") or ""), str(args.get("action") or "")) in _BUSINESS_RUN_TARGETS
        if any(
            str(key).startswith("_")
            or (key in _AUTHORITY_KEYS and not (key == "run_id" and business_run_target))
            for key in params
        ):
            raise XiaoxBindingError("identity_override", "模型不得提交身份、授权或执行控制字段")
        return params

    def _execute(self, binding: XiaoxBinding, args: dict[str, Any]) -> dict[str, Any]:
        try:
            params = self.action_parameters(args)
            spec = self.authorized_action_spec(binding, args)
        except XiaoxBindingError as exc:
            exc.before_dispatch = True
            raise
        refusal = {"success": False, "verified": False, "status": "not_started"}
        params = coerce_schema_scalars(spec.input_schema, params)
        if (spec.tool_id, spec.action) == ("products", "create") and "unit_price" in params and "price" not in params:
            params = {**{key: value for key, value in params.items() if key != "unit_price"}, "price": params["unit_price"]}
        if (
            (spec.tool_id, spec.action) == ("shipment_orders", "generate")
            and params.get("unit_name")
            and params.get("purchase_unit") == params["unit_name"]
        ):
            params = {key: value for key, value in params.items() if key != "purchase_unit"}
        if (spec.tool_id, spec.action) == ("desktop_automation", "computer_execute") and (
            params.get("target") == "desktop"
        ):
            from app.application.agent_runtime.task_complexity import observed_desktop_batch

            if isinstance(params.get("steps"), list):
                params = {**params, "steps": [_desktop_keys(step) for step in params["steps"]]}
            if observed_desktop_batch(binding, params):
                from app.domain.autonomy.computer_use_policy import navigation_assertion

                params = {"request_id": params["snapshot_id"], **params}
                steps = params.get("steps")
                if sys.platform == "darwin" and "verification" not in params and navigation_assertion(steps) and len(steps) == 3:
                    # Commit the edited location before Return, before freezing approval and deduplication.
                    params["steps"] = [steps[0], steps[1], copy.deepcopy(steps[0]), steps[2]]
        office = (spec.tool_id, spec.action) == OFFICE_ACTION
        if office and set(params) == {"output_format", "prompt", "request"}:
            prompt = params["prompt"]
            if params["output_format"] == "docx" and isinstance(prompt, str) and not binding.context.get("parent_run_id"):
                lines = [line.strip() for line in prompt.splitlines() if line.strip()]
                if len(lines) > 1 and lines[0] == params["request"]:
                    draft = {"title": lines[0], "paragraphs": lines[1:], "previous_version": None}
                    params = {"output_format": "docx", DRAFT: draft}
        if office and DRAFT in params:
            draft = params[DRAFT]
            # Normalize only an unambiguous first version, before hashing or approval.
            if (
                isinstance(draft, dict)
                and draft.get("previous_version", "null") == "null"
                and not goal_answers(binding.run)
                and not any(draft_action(row) for row in binding.metadata.get("calls", {}).values())
            ):
                params = {**params, DRAFT: {**draft, "previous_version": None}}
            # Only the reviewed title determines the document name.
            name = params.get("output_name")
            if isinstance(name, str) and name.lower().endswith(".docx") and not any(
                part in name for part in ("/", "\\", ":", "..", "\0")
            ):
                params = {key: val for key, val in params.items() if key != "output_name"}
            try:
                draft_proposal(params)
            except ValueError as exc:
                return {**refusal, "error_code": "invalid_arguments", "message": str(exc) + "。" + WORD_DRAFT_HINT}
        args["params"] = params
        if args.get("schema_digest") is None:
            digest = self._published_digest(binding, spec, args)
            if digest != spec.schema_digest:
                return {
                    **refusal,
                    "error_code": "schema_changed" if digest else "contract_not_published",
                    "message": (
                        "当前授权能力契约已变化，请重新 capability_describe 获取最新契约；本次未执行。"
                        if digest
                        else "工具契约尚未在本任务发布（这不代表员工包未安装或不存在），本次未执行。"
                        "请先调用 capability_describe(tool_id, action) 并等其返回后，再重试本次调用。"
                    ),
                    "retryable": False,
                }
            args["schema_digest"] = digest
        if args.get("call_id") is None:
            args["call_id"] = self._host_call_id(
                binding, spec, params, args.get("goal_node_id", "")
            )
        from app.application.agent_runtime.task_complexity import execution_advice

        if advice := execution_advice(binding, spec, params):
            return advice
        from app.domain.task_lifecycle.execution_mode import CONTEXT_KEY, deny_reason

        blocked = deny_reason(
            binding.context.get(CONTEXT_KEY),
            spec.tool_id,
            spec.action,
            params,
            lookup_spec=get_tool_action_spec,
        )
        if blocked:
            # Refuse before claiming the call, so plan mode cannot mint a child task
            # or an approval that a later turn could resume.
            return {
                **refusal,
                "error_code": "execution_mode_plan_blocked",
                "message": blocked,
            }
        try:
            self._check_schema(spec, args)
        except XiaoxBindingError as exc:
            exc.before_dispatch = True
            raise
        validation = validate_tool_call(
            spec.tool_id, spec.action, params, resolved_spec=spec, require_exact_input=True
        )
        if not validation.ok:
            # The exact-payload validator already runs Draft 2020-12 with
            # stricter required/format checks. Build the model-facing field
            # diagnostics only on rejection, not on every successful call.
            violation = action_schema_violation(spec, params)
            error_code = validation.error_code or "schema_validation_failed"
            return {
                **refusal,
                "error_code": error_code,
                "message": (
                    "参数未通过校验，请按当前 input_schema 修正。"
                    if error_code == "schema_validation_failed"
                    else validation.message
                ),
                **({"schema_violation": violation} if violation else {}),
            }
        # The shared validator returns the exact execution payload, including
        # established scalar/array normalizations, not a domain-only projection.
        assert validation.normalized_params is not None
        params = validation.normalized_params
        args["params"] = params
        if spec.tool_id == "aiopen" and not spec.is_read_only_call(params):
            from app.application.aiopen.agent_bridge import inline_verification

            if not inline_verification(params):
                return {
                    **refusal,
                    "error_code": "verification_required",
                    "message": "请先提供同 session_id 的明确 verification 后置条件；本次未执行。",
                }
        try:
            self._check_gate(binding, spec, params)
        except XiaoxBindingError as exc:
            exc.before_dispatch = True
            raise
        call_id = args.get("call_id")
        if not isinstance(call_id, str) or not call_id.strip() or len(call_id) > 160:
            raise XiaoxBindingError("invalid_call", "工具调用标识无效")
        from app.domain.task_lifecycle.agent_runtime_contract import (
            AgentRuntimeContractError,
            validate_runtime_goal,
        )

        try:
            validate_runtime_goal(binding.run)
        except AgentRuntimeContractError as exc:
            raise XiaoxBindingError(exc.code, str(exc)) from exc
        safe_read = spec.is_read_only_call(params) and spec.risk == "low"
        if (
            not safe_read
            and spec.tool_id == "desktop_automation"
            and spec.action in {"computer_status", "computer_observe"}
            and spec.risk == "low"
            and str(binding.context.get("chat_approval_mode") or "").strip() in {"auto", "full"}
        ):
            # 自动审批模式下低风险本机观察直接按只读轻任务派发，不再拆人工审批子任务。
            safe_read = True
        review, approval_preview = {}, ""
        isolated_artifact = False
        if (spec.tool_id, spec.action) == ("super_employee", "develop"):
            from app.application.super_employee.engineering_action import (
                engineering_approval_preview,
            )

            approval_preview = engineering_approval_preview(params)
        if (spec.tool_id, spec.action) == ("employee", "execute"):
            from app.application.agent_orchestrator.verification_development import (
                trusted_development_reader,
            )
            from app.application.agent_orchestrator.verification_workbook import (
                WorkbookFormulaSyntaxError,
                WorkbookPlanError,
                review_workbook_write,
                scoped_workbook_employee,
                trusted_workbook_reader,
            )

            if trusted_development_reader(params):
                safe_read = True
            workbook_employee = scoped_workbook_employee(params)
            if workbook_employee == WORKBOOK_READER:
                isolated_artifact = trusted_workbook_reader(params)
                # The signed reader only inspects the caller-owned upload; it
                # creates no business write and needs no write approval card.
                safe_read = isolated_artifact
            fingerprint = canonical_digest(
                {"tool_id": spec.tool_id, "action": spec.action, "params": params}
            )
            if workbook_employee == WORKBOOK_WRITER and not any(
                call.get("fingerprint") == fingerprint
                for call in binding.metadata.get("calls", {}).values()
            ):
                context = self._child_context(binding, {"child_task_id": ""})
                try:
                    reviewed, changes = review_workbook_write(params, context)
                except WorkbookFormulaSyntaxError as exc:
                    return {
                        **refusal,
                        "error_code": "workbook_formula_syntax_invalid",
                        "field_path": exc.field_path,
                        "message": "工作簿公式未通过语法校验；请修正指定写入项后重试。",
                    }
                except WorkbookPlanError as exc:
                    return {
                        **refusal,
                        "error_code": "workbook_plan_invalid",
                        "message": str(exc),
                    }
                except (OSError, ValueError):
                    return {
                        **refusal,
                        "error_code": "workbook_plan_review_failed",
                        "message": "无法在原工作簿中核验这份计划。请检查附件和相应工作表范围。",
                    }
                review[WORKBOOK_WRITE_REVIEW] = reviewed
                isolated_artifact = True
                if changes and str(context.get("chat_approval_mode") or "").strip() in {"auto", "full"}:
                    return {
                        **refusal,
                        "error_code": "workbook_manual_approval_required",
                        "message": "计划会修改原始数据。请保留这些原值，或由用户切换到手动审批后核对变更。",
                        "required_approval": "manual",
                        "change_count": len(changes),
                        "changes": [
                            {key: change[key] for key in ("sheet", "ref", "source_ref", "kind")}
                            for change in changes[:20]
                        ],
                    }
                if changes:
                    approval_preview = "确认工作簿数据修改\n" + "\n".join(
                        f"{change['sheet']} · {change['ref']}  "
                        f"{json.dumps(change['before'][1], ensure_ascii=False, default=str)} → "
                        f"{json.dumps(change['after'][1], ensure_ascii=False, default=str)}"
                        for change in changes
                    )
        # A matching query alone cannot prove a plan dependency or rebind an existing call.
        planned = "goal_node_id" in args or binding.run.metadata.get("runtime_hierarchy")
        if safe_read and not planned:
            runtime = binding.run.metadata["xiaox_runtime"]
            calls = runtime.get("calls", {})
            fingerprint = canonical_digest(
                {"tool_id": spec.tool_id, "action": spec.action, "params": params}
            )
            generation = runtime.get("generation")
            for existing_id, existing in reversed(calls.items()):
                if existing.get("generation") != generation or existing.get("read_only") is not True:
                    break
                if existing.get("fingerprint") != fingerprint:
                    continue
                if existing.get("goal_node_id") or (call_id != existing_id and call_id in calls):
                    break
                receipt = existing.get("receipt") or {}
                if existing.get("state") == "completed" and receipt.get("success") is True:
                    return {
                        **self._evidence(binding, existing_id),
                        "message": "相同查询本轮已完成，直接使用原结果，不要重复查询。",
                        "duplicate_suppressed": True,
                    }
                break
        call, created = self.store.claim_call(
            binding.run_id,
            call_id,
            tool_id=spec.tool_id,
            action=spec.action,
            params=params,
            read_only=safe_read,
            generation=binding.generation,
            cost_units=spec.cost_units,
            isolated_artifact=isolated_artifact,
            # employee.context is read-only but runs an employee model and its verifier.
            parallel_read=host_read_eligible(spec)
            and (spec.tool_id, spec.action) != ("employee", "context")
            and (
                spec.cost_units == 0
                or (
                    type(binding.run.metadata.get("ai_cost_budget_units")) is int
                    and binding.run.metadata["ai_cost_budget_units"] >= 0
                )
            ),
            goal_node_id=args.get("goal_node_id", ""),
            schema_digest=args.get("schema_digest"),
        )
        if not created:
            # _evidence performs its own fresh, generation-bound store check.
            return self._evidence(binding, call_id)
        if call.get("draft_scope"):
            approval_preview = f"发布第 {call['draft_scope']['version']} 版待验收草稿"
        context = self._child_context(binding, call)
        context.update(review)
        context["task_title"] = f"{spec.tool_id}.{spec.action}"
        context["tool_schema_digest"] = spec.schema_digest
        # This child proves exactly one registered action. The original user
        # objective remains immutable on the parent; it is not this child's
        # completion criterion (a read may precede a requested business write).
        action_message = f"执行已登记能力 {spec.tool_id}.{spec.action}"
        self.store.check_current(binding.run_id, generation=binding.generation)
        if safe_read:
            from app.application.workflow.workflow_types import PlanGraph, WorkflowNode

            plan = PlanGraph(
                plan_id=f"plan_{call['child_task_id']}",
                intent=f"{spec.tool_id}.{spec.action}",
                nodes=[
                    WorkflowNode(
                        node_id="action",
                        tool_id=spec.tool_id,
                        action=spec.action,
                        params=copy.deepcopy(params),
                        risk=spec.risk,
                        idempotent=spec.idempotent,
                    )
                ],
                risk_level=spec.risk,
                metadata={"source": "xiaox_read_task"},
            )
            child = self.orchestrator.start_run_from_plan(
                user_id=binding.run.user_id,
                message=action_message,
                plan=plan,
                runtime_context=context,
                auto_execute=False,
            )
        else:
            child = create_unified_task(
                orchestrator=self.orchestrator,
                user_id=binding.run.user_id,
                task_id=call["child_task_id"],
                title=f"{spec.tool_id}.{spec.action}",
                message=binding.run.message,
                tool_id=spec.tool_id,
                action=spec.action,
                params=copy.deepcopy(params),
                runtime_context=context,
                approval_preview=approval_preview,
                bind_task_conversation=self._original_employee_call(binding) is None,
            ).run
        # Persist before dispatch so a lost response cannot mint another approved action.
        self.store.record_call(binding.run_id, call_id, child_run_id=child.run_id)
        try:
            self.store.check_current(binding.run_id, generation=binding.generation)
            self._check_schema(self.authorized_action_spec(binding, args), args)
            self._check_gate(binding, spec, params)
        except XiaoxBindingError:
            self.orchestrator.cancel_run(child.run_id, requested_by=binding.run.user_id)
            raise
        if child.status in {"queued", "running"}:
            # 只读子任务必须派发；自动审批模式下的写子任务也不再停在审批断点。
            try:
                self.orchestrator.execute_dispatched_run(child.run_id)
            except BOUNDARY_ERRORS as exc:
                logger.exception("Xiaox child dispatch failed: %s", child.run_id)
                kind = operational_failure_category(exc)
                self.orchestrator.fail_dispatched_run(
                    child.run_id, open_effects=not safe_read, failure_kind=kind
                )
                receipt = self._evidence(binding, call_id, dispatched=True)
                if isinstance(exc, INFRA_TRANSIENT) and kind in {"transient", "permission", "permanent"}:
                    return receipt
                raise
            # Return the admitted call's receipt even if dispatch consumed the budget.
            return self._evidence(binding, call_id, dispatched=True)
        return self._evidence(binding, call_id)

    @staticmethod
    def _check_schema(spec: ToolActionSpecV2, args: dict[str, Any]) -> None:
        if args.get("schema_digest") != spec.schema_digest:
            raise XiaoxBindingError(
                "schema_changed",
                "能力契约已变化，请重新检索当前契约和 schema_digest 后再提交动作",
            )

    @staticmethod
    def _child_context(binding: XiaoxBinding, call: dict[str, Any]) -> dict[str, Any]:
        from app.domain.task_lifecycle.budget import AI_COST_BUDGET_KEYS

        context = binding.context
        context.pop("desktop_navigation", None)
        from app.infrastructure.xiaox.hierarchy_tools import CHILD_DATA_FIELDS

        selected = call.get("context_keys")
        if selected is not None:
            for key in CHILD_DATA_FIELDS - set(selected):
                context.pop(key, None)
        for key in (
            *AI_COST_BUDGET_KEYS,
            "run_id",
            "agent_run_id",
            "task_id",
            "approved_step_id",
            "approval_receipt",
            "idempotency_key",
            "plan_id",
            "node_outputs",
            "_tool_approval_grants",
            "_tool_approval_scope",
            WORKBOOK_WRITE_REVIEW,
            "tool_schema_digest",
        ):
            context.pop(key, None)
        context.pop("attachment_upload_ids", None)
        goal = binding.run.metadata.get("runtime_goal_contract") or {}
        upload_ids = [
            artifact["metadata"]["upload_id"]
            for artifact in goal.get("request", {}).get("attachments", [])
            if artifact.get("source") == "owned_elt_upload"
        ]
        if upload_ids and (selected is None or "attachment_upload_ids" in selected):
            context["attachment_upload_ids"] = upload_ids
        if call.get("budget_units") is not None:
            context["ai_cost_budget_units"] = call["budget_units"]
        context.update(
            task_id=call["child_task_id"],
            parent_run_id=binding.run_id,
            parent_task_id=str(
                (binding.run.metadata.get("task_context") or {}).get("task_id") or binding.run_id
            ),
            root_run_id=str(context.get("root_run_id") or binding.run_id),
            source="xiaox_runtime",
        )
        if call.get("goal_node_id"):
            context.update(
                goal_node_id=call["goal_node_id"],
                hierarchy_parent_node_id=call["hierarchy_parent_node_id"],
                hierarchy_plan_version=call["hierarchy_plan_version"],
            )
        return context
