"""Read-only projections of the execution contract and live account authority.

ToolActionSpecV2 owns the contract. This module never registers another tool,
executes a capability, or treats installation as an account permission.
"""

from __future__ import annotations

import math
import re
import unicodedata
from collections import OrderedDict
from collections.abc import Callable, Iterable
from copy import deepcopy
from dataclasses import replace
from threading import Lock
from typing import Any

from app.application.agent_orchestrator.tool_spec import ToolActionSpecV2, build_tool_specs_v2
from app.application.workflow.tool_profile import RETIRED_PLANNER_TOOLS
from app.domain.dataset_rag.vector_similarity import cosine_similarity
from app.utils.operational_errors import RECOVERABLE_ERRORS

_EMPLOYEE_OBSERVATION_LIMIT = 100


def _project_registry(
    *, include_aiopen: bool = False, specs: dict[tuple[str, str], ToolActionSpecV2] | None = None
) -> dict[str, Any]:
    specs = build_tool_specs_v2() if specs is None else specs
    result: dict[str, Any] = {}
    for (tool_id, action), spec in sorted(specs.items()):
        if tool_id in RETIRED_PLANNER_TOOLS or (
            spec.availability == "aiopen" and not include_aiopen
        ):
            continue
        if include_aiopen and tool_id == "aiopen":
            from app.application.aiopen.agent_bridge import supports_aiopen_step

            if not supports_aiopen_step(action):
                continue
        tool = result.setdefault(
            tool_id,
            {"description": spec.description, "availability": "shared", "actions": {}},
        )
        tool["actions"][action] = deepcopy(spec.to_dict())
    return result


def workflow_tool(tool_id: str) -> dict[str, Any] | None:
    """Project one tool with the same planner visibility as the unscoped catalog."""
    return _project_registry(specs=build_tool_specs_v2(tool_id=tool_id)).get(tool_id)


def _approval_required_actions(registry: dict[str, Any]) -> set[tuple[str, str]]:
    from app.application.tools.registered_capabilities import capability_approval_node_ids
    from app.application.workflow.workflow_types import (
        PlanGraph,
        WorkflowNode,
        normalize_workflow_risk,
    )

    nodes = [
        WorkflowNode(
            node_id=f"{tool_id}.{action}",
            tool_id=tool_id,
            action=action,
            risk=normalize_workflow_risk(spec["risk"]),
            idempotent=spec["idempotent"],
        )
        for tool_id, tool in registry.items()
        for action, spec in tool["actions"].items()
    ]
    plan = PlanGraph(
        plan_id="capability_discovery",
        intent="Read current capability admission policy",
        nodes=nodes,
    )
    approvals = set(capability_approval_node_ids(plan))
    return {(node.tool_id, node.action) for node in nodes if node.node_id in approvals}


def _authorized_registry(
    registry: dict[str, Any], context: dict[str, Any], *, specs
) -> tuple[dict[str, Any], Any]:
    """Narrow the detached metadata owned by this projection, never the cached specs."""
    from app.application.agent_orchestrator.tool_permission import (
        actor_tool_denial,
        catalog_listing,
    )
    from app.application.workflow.planning_graph_policy import filter_registry_for_profile
    from app.application.workflow.tool_profile import resolve_tool_execution_profile
    from app.domain.shared_services.auth_service import get_auth_service
    from app.infrastructure.auth.agent_mod_scope import _bound_actor

    actor = _bound_actor(context)
    trusted = {key: value for key, value in context.items() if key != "_tool_approval_scope"}

    # One bound actor and one synchronous projection. Never retain decisions
    # on the actor, in the request context or in a subsequent dispatch.
    permissions = (
        None if actor.role == "admin" else frozenset(get_auth_service().get_user_permissions(actor))
    )

    def denied(tool_id, action, params):
        with catalog_listing():
            return actor_tool_denial(
                tool_id,
                action,
                trusted,
                params,
                resolved_actor=actor,
                resolved_spec=specs.get((tool_id, action)),
                catalog_permissions=permissions,
            )

    visible: dict[str, Any] = {}
    for tool_id, tool in filter_registry_for_profile(
        registry, resolve_tool_execution_profile(context), actor=trusted.get("_actor_authorization")
    ).items():
        actions: dict[str, Any] = {}
        for action, projected in tool["actions"].items():
            if tool_id == "kellai":
                from app.application.tools.kellai import connection_scope

                if connection_scope(trusted, action).get("available") is not True:
                    continue
            owner_mod = projected.get("owner_mod_id")
            if owner_mod and owner_mod != (context.get("_mod_authorization") or {}).get("mod_id"):
                continue
            params: dict[str, Any] = {}
            event = trusted.get("_employee_event_binding")
            if (tool_id, action) == ("employee", "execute") and isinstance(event, dict):
                params["employee_id"] = event.get("employee_id")
                projected["input_schema"]["properties"]["employee_id"]["enum"] = [params["employee_id"]]
            if (tool_id, action) == ("business_db", "read"):
                entity_schema = projected["input_schema"].get("properties", {}).get("entity", {})
                entities = [
                    str(entity)
                    for entity in entity_schema.get("enum", [])
                    if denied(tool_id, action, {"entity": entity}) is None
                ]
                if not entities:
                    continue
                entity_schema["enum"] = entities
                params["entity"] = entities[0]
            if denied(tool_id, action, params) is None:
                if (tool_id, action) == ("super_employee", "develop"):
                    from app.application.workspaces import get_workspace_registry

                    ids = sorted(workspace.id for workspace in get_workspace_registry().list())
                    if not ids:
                        continue
                    projected["input_schema"]["properties"]["workspace_id"]["enum"] = ids
                actions[action] = projected
        if actions:
            visible[tool_id] = {**tool, "actions": actions}
    if not trusted.get("tenant_id"):
        from app.infrastructure.auth.tenant_context import is_platform_admin
        from app.mod_sdk.duty_roster import all_planned_duty_employee_ids

        platform_employee_dispatch = is_platform_admin(actor) and not trusted.get("_mod_authorization")
        employees = visible.get("employee", {}).get("actions", {})
        if platform_employee_dispatch and "execute" in employees:
            employee_schema = employees["execute"]["input_schema"]["properties"]["employee_id"]
            formal = all_planned_duty_employee_ids()
            employee_schema["enum"] = sorted(formal.intersection(employee_schema.get("enum", formal)))
        approvals = _approval_required_actions(visible)
        for tool_id in list(visible):
            visible[tool_id]["actions"] = {
                action: spec
                for action, spec in visible[tool_id]["actions"].items()
                if (tool_id, action) not in approvals
                # Platform external tools retain their live admin gate and core
                # approval without inventing a business tenant for the operator.
                or (tool_id == "super_employee" and action in {"execute", "develop"})
                or (platform_employee_dispatch and (tool_id, action) == ("employee", "execute"))
            }
            if not visible[tool_id]["actions"]:
                del visible[tool_id]
    return visible, actor


def workflow_registry(
    runtime_context: dict[str, Any] | None = None, *, include_aiopen: bool = False
) -> dict[str, Any]:
    """Internal metadata without context; live authorized projection with context."""
    specs = build_tool_specs_v2()
    registry = _project_registry(include_aiopen=include_aiopen, specs=specs)
    if runtime_context is None:
        return registry
    try:
        return _authorized_registry(registry, dict(runtime_context), specs=specs)[0]
    except RECOVERABLE_ERRORS:
        return {}


def authorized_tool_specs(
    context: dict[str, Any],
    *,
    include_aiopen: bool = False,
    specs: dict[tuple[str, str], ToolActionSpecV2] | None = None,
    raise_on_unavailable: bool = False,
    within_scope: Callable[[ToolActionSpecV2, Any], bool] | None = None,
) -> dict[tuple[str, str], ToolActionSpecV2]:
    """Project live actor restrictions into each digest and recheck on dispatch."""
    from app.infrastructure.auth.agent_mod_scope import _bound_actor

    specs = build_tool_specs_v2() if specs is None else specs
    try:
        registry, actor = _authorized_registry(
            _project_registry(include_aiopen=include_aiopen, specs=specs), context, specs=specs
        )
        projected = {
            (tool_id, action): replace(specs[tool_id, action], input_schema=metadata["input_schema"])
            for tool_id, tool in registry.items()
            for action, metadata in tool["actions"].items()
        }
        if within_scope is not None:
            # Only narrow an already authorized batch. Never publish it after login revocation.
            projected = {k: spec for k, spec in projected.items() if within_scope(spec, actor)}
            _bound_actor(context)
        return projected
    except RECOVERABLE_ERRORS:
        if raise_on_unavailable:
            raise
        return {}


def available_employees(
    context: dict[str, Any], *, include_execution_facts: bool = True
) -> list[dict[str, Any]]:
    from pathlib import Path

    from app.application.agent_orchestrator.tool_permission import actor_tool_denial
    from app.application.employee_runtime.loader import (
        candidate_pack_ids,
        load_employee_pack_from_disk,
        pack_has_direct_python_runtime,
        parse_employee_config_v2,
        resolve_pack_dir,
        verify_direct_python_pack_trust,
    )
    from app.application.employee_runtime.tool_scope import (
        catalog_action_names,
        host_employee_denial,
    )
    from app.infrastructure.auth.agent_mod_scope import _bound_actor
    from app.infrastructure.auth.tenant_context import is_platform_admin
    from app.mod_sdk.employee_directory import build_employee_directory

    platform = is_platform_admin(_bound_actor(context)) and not context.get("_mod_authorization")
    registry = workflow_registry(context)
    employee_actions = (registry.get("employee") or {}).get("actions") or {}
    if "list" not in employee_actions or actor_tool_denial("employee", "list", context):
        return []
    directory = build_employee_directory(include_management=True, include_admin=bool(platform))
    if "execute" not in employee_actions or actor_tool_denial("employee", "execute", context):
        return []
    selected_ids = employee_actions["execute"]["input_schema"]["properties"]["employee_id"].get("enum")
    employees = [
        {"employee_id": row["pack_id"], **row}
        for row in directory
        if (selected_ids is None or row["pack_id"] in selected_ids)
        and row.get("runtime_ok") is True
        and row.get("enabled") is not False
        and (pack_dir := resolve_pack_dir(str(row["pack_id"]))) is not None
        and pack_has_direct_python_runtime(pack_dir)
        and verify_direct_python_pack_trust(pack_dir)[0]
        and host_employee_denial(candidate_pack_ids(str(row["pack_id"])), {}, context) is None
    ]
    for row in employees:
        row.update(allowed_actions=[], actions_status="unknown")
        try:
            # Optional installed metadata never expands the live account gate.
            # A missing/corrupt pack observation remains explicit, not a grant.
            if not isinstance(resolve_pack_dir(row["employee_id"]), Path):
                continue
            manifest = load_employee_pack_from_disk(row["employee_id"])["manifest"]
            row["allowed_actions"] = catalog_action_names(registry, manifest, parse_employee_config_v2(manifest))
            row["actions_status"] = "observed"
        except RECOVERABLE_ERRORS:
            pass
    if not include_execution_facts:
        return employees
    facts = _employee_execution_facts(context, {row["employee_id"] for row in employees})
    return [{**row, "execution_facts": facts[row["employee_id"]]} for row in employees]


def _employee_execution_facts(
    context: dict[str, Any], employees: set[str]
) -> dict[str, dict[str, Any]]:
    """Observe bounded original task evidence; never select, reserve, or execute.

    Counts describe distinct tasks in a recent scoped sample. Verification is
    the integrity of their historical host reports, not a fresh business audit
    or a capacity promise. The original dispatcher remains the resource owner.
    """
    from datetime import UTC, datetime

    from app.application.agent_orchestrator.run_models import AgentRun, utc_now_iso
    from app.application.agent_orchestrator.run_repository import get_agent_run_repository
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_orchestrator.run_state_dimensions import run_state_dimensions
    from app.application.agent_orchestrator.task_execution_models import same_execution_run
    from app.application.agent_orchestrator.task_execution_repository import (
        get_task_execution_repository,
    )
    from app.application.agent_orchestrator.task_execution_sql_repository import (
        SQLAlchemyTaskExecutionRepository,
    )
    from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run
    from app.application.agent_orchestrator.worker_repository import (
        TaskStorageMismatch,
        assert_shared_task_storage,
    )
    from app.domain.task_lifecycle.agent_runtime_contract import validate_runtime_goal
    from app.domain.task_lifecycle.agent_runtime_results import model_unsettled
    from app.domain.task_lifecycle.subtask_contract import validate_contract

    if not employees:
        return {}
    observed_at = utc_now_iso()
    unknown: dict[str, Any] = {
        "source": "original_agent_sql",
        "scope": "owner_tenant_mod",
        "observed_at": observed_at,
        "status": "unknown",
        "sample": {
            "unit": "recent_scoped_runs",
            "limit": _EMPLOYEE_OBSERVATION_LIMIT,
            "task_count": 0,
            "truncated": False,
        },
        "workload": dict.fromkeys(("active", "queued", "waiting", "unknown", "leased")),
        "history": {
            "status": "unknown",
            "verified_completed": None,
            "unverified_completed": None,
            "failed": None,
        },
        "capacity": {"status": "unknown", "limit": None, "available_slots": None},
    }
    unavailable = {employee: deepcopy(unknown) for employee in employees}
    scope = (
        str(context.get("user_id") or ""),
        str(context.get("tenant_id") or ""),
        str((context.get("_mod_authorization") or {}).get("mod_id") or ""),
    )
    if not all(scope[:2]) or any(
        context.get(key) not in (None, "") and str(context[key]) != scope[2]
        for key in ("mod_id", "active_mod_id")
    ):
        return unavailable
    try:
        repository = get_agent_run_repository()
        if not isinstance(repository, SQLAlchemyAgentRunRepository):
            return unavailable
        candidates = repository.list_recent(
            user_id=scope[0],
            tenant_id=scope[1],
            mod_id=scope[2],
            limit=_EMPLOYEE_OBSERVATION_LIMIT + 1,
        )
        partial = len(candidates) > _EMPLOYEE_OBSERVATION_LIMIT
        runs: list[tuple[str, AgentRun]] = []
        seen: set[str] = set()
        for candidate in candidates[:_EMPLOYEE_OBSERVATION_LIMIT]:
            identity = str((candidate.metadata.get("task_context") or {}).get("task_id") or "")
            if not identity or identity in seen:
                partial = partial or not identity
                continue
            seen.add(identity)
            task = repository.get_task(user_id=scope[0], tenant_id=scope[1], task_id=identity)
            run = repository.get(task.active_run_id) if task is not None else None
            if (
                run is None
                or (run.user_id, tenant_id_of_run(run), mod_id_of_run(run)) != scope
                or (run.metadata.get("task_context") or {}).get("task_id") != identity
            ):
                partial = True
                continue
            employee = str((run.metadata.get("runtime_context") or {}).get("employee_id") or "")
            if employee not in employees:
                continue
            if "subtask_contract" in run.metadata:
                try:
                    contract = validate_contract(run.metadata["subtask_contract"])
                    if (contract.run_id, contract.task_id, contract.employee_id) != (
                        run.run_id,
                        identity,
                        employee,
                    ) or (contract.owner_id, contract.tenant_id, contract.mod_id) != scope:
                        partial = True
                        continue
                except ValueError:
                    partial = True
                    continue
            runs.append((employee, run))
    except RuntimeError as exc:
        if str(exc) != "durable AgentRun repository unavailable":
            raise
        return unavailable
    except RECOVERABLE_ERRORS:
        return unavailable
    facts = deepcopy(unavailable)
    for item in facts.values():
        item["status"] = "partial" if partial else "observed"
        item["sample"]["truncated"] = len(candidates) > _EMPLOYEE_OBSERVATION_LIMIT
        item["workload"] = dict.fromkeys(item["workload"], 0)
        item["history"].update(verified_completed=0, unverified_completed=0, failed=0)
    leases = None
    try:
        queue = get_task_execution_repository()
        if isinstance(queue, SQLAlchemyTaskExecutionRepository):
            assert_shared_task_storage(repository, queue)
            leases = queue.list_for_run_ids([run.run_id for _, run in runs])
    except TaskStorageMismatch:
        pass
    except RuntimeError as exc:
        if str(exc) != "durable task execution queue unavailable":
            raise
    except RECOVERABLE_ERRORS:
        pass
    if leases is None:
        for item in facts.values():
            item["status"], item["workload"]["leased"] = "partial", None
    now = datetime.fromisoformat(observed_at)
    for employee, run in runs:
        item = facts[employee]
        item["sample"]["task_count"] += 1
        try:
            phases = run_state_dimensions(run)
            execution = leases.get(run.run_id) if leases is not None else None
            if execution is not None and not same_execution_run(run, execution):
                item["status"], item["workload"]["leased"] = "partial", None
                execution = None
            if execution is not None and execution.state in {"claimed", "running"}:
                expires = datetime.fromisoformat(execution.lease_expires_at or "")
                if execution.lease_owner and expires.replace(tzinfo=expires.tzinfo or UTC) > now:
                    if item["workload"]["leased"] is not None:
                        item["workload"]["leased"] += 1
            uncertain = (
                phases["execution_status"] in {"unknown", "partial"}
                or (run.metadata.get("recovery") or {}).get("state")
                == "manual_reconciliation_required"
                or (execution is not None and execution.state == "unknown")
            )
            verified = phases["verification_status"] == "passed" and not uncertain
            if run.metadata.get("runtime_type") == "xiaox":
                uncertain = uncertain or model_unsettled(run.metadata.get("xiaox_runtime") or {})
                try:
                    validate_runtime_goal(run)
                except ValueError:
                    verified = False
            if run.status == "completed":
                verified = (
                    verified
                    and not uncertain
                    and phases["execution_status"] == "completed"
                    and all(step.status in {"completed", "skipped"} for step in run.steps)
                    and not _limited_completion_reports(run)
                )
                item["history"]["verified_completed" if verified else "unverified_completed"] += 1
                if verified:
                    item["history"]["status"] = "observed"
            elif run.status in {"failed", "rejected", "timed_out"}:
                item["history"]["failed"] += 1
            if uncertain:
                item["workload"]["unknown"] += 1
            elif run.status in {"running", "retrying", "claimed"}:
                item["workload"]["active"] += 1
            elif run.status in {"queued", "planning"}:
                item["workload"]["queued"] += 1
            elif run.status in {"waiting_user", "paused", "blocked"}:
                item["workload"]["waiting"] += 1
        except (KeyError, TypeError, ValueError):
            # A malformed historical observation cannot become a zero-risk
            # worker or a fabricated successful outcome.
            item["status"] = "partial"
            item["workload"]["unknown"] += 1
    return facts


def _limited_completion_reports(run: Any) -> bool:
    """An intact admission/transport report is not verified business history."""
    from app.application.agent_orchestrator.run_state_dimensions import _child_receipts
    from app.domain.task_lifecycle.results import verification_supports_business_completion

    latest = {call.step_id: call for call in run.tool_calls}
    reports = [
        call.metadata["verification"]
        for call in latest.values()
        if isinstance(call.metadata.get("verification"), dict)
    ]
    reports.extend(
        report
        for row in _child_receipts(run)
        for report in ((row.get("receipt") or {}).get("verification") or {}).get("steps", [])
    )
    return bool(reports) and not verification_supports_business_completion(
        {"status": "verified", "steps": reports}
    )


def capability_history_rates(
    context: dict[str, Any], identities: set[str]
) -> dict[str, float]:
    """Observe original SQL receipts within the same owner, tenant and Mod."""
    from app.application.agent_orchestrator.result_verification import (
        _accepted_report_valid,
        latest_step_call,
        pending_execution_receipt,
    )
    from app.application.agent_orchestrator.run_repository import get_agent_run_repository
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run
    from app.domain.task_lifecycle.results import (
        execution_result_outcome_unknown,
        verification_supports_business_completion,
    )

    scope = (
        str(context.get("user_id") or ""),
        str(context.get("tenant_id") or ""),
        str((context.get("_mod_authorization") or {}).get("mod_id") or ""),
    )
    if not identities or not all(scope[:2]) or any(
        context.get(key) not in (None, "") and str(context[key]) != scope[2]
        for key in ("mod_id", "active_mod_id")
    ):
        return {}
    counts: dict[str, dict[str, Any]] = {}
    seen: set[tuple[str, str]] = set()
    try:
        repository = get_agent_run_repository()
        if not isinstance(repository, SQLAlchemyAgentRunRepository):
            return {}
        runs = repository.list_recent(
            user_id=scope[0], tenant_id=scope[1], mod_id=scope[2],
            limit=_EMPLOYEE_OBSERVATION_LIMIT,
        )
        for run in runs:
            if (run.user_id, tenant_id_of_run(run), mod_id_of_run(run)) != scope:
                continue
            for step in run.steps:
                identity = f"{step.tool_id}.{step.action}"
                if identity not in identities:
                    continue
                key = (run.run_id, step.step_id)
                if key in seen:
                    continue
                seen.add(key)
                call = latest_step_call(run, step)
                if (
                    call is None or (call.tool_id, call.action) != (step.tool_id, step.action)
                    or execution_result_outcome_unknown(call.output, include_execution=True)
                    or pending_execution_receipt(call.output, include_blocked=True)
                ):
                    continue
                bucket = counts.setdefault(
                    identity, {"status": "observed", "verified_completed": 0, "failed": 0}
                )
                report = call.metadata.get("verification") or {}
                contract = call.metadata.get("verification_contract") or {}
                if (
                    step.status == "completed" and call.status == "completed"
                    and call.output.get("success") is True
                    and _accepted_report_valid(run, step, call)
                    and verification_supports_business_completion(report)
                    and (report.get("status") == "verified" or contract.get("read_only") is True)
                ):
                    bucket["verified_completed"] += 1
                elif step.status == "failed" and call.status == "failed":
                    bucket["failed"] += 1
    except RECOVERABLE_ERRORS + (RuntimeError, KeyError, TypeError):
        return {}
    return {identity: historical_success_rate(history) for identity, history in counts.items()}


def capability_entries(runtime_context: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """AIOPEN and planner views retain the same capability identity and schemas."""
    entries: list[dict[str, Any]] = []
    registry = workflow_registry(runtime_context)
    approvals = _approval_required_actions(registry)
    for tool_id, tool in registry.items():
        for action, spec in tool["actions"].items():
            identity = f"{tool_id}.{action}"
            entries.append(
                {
                    **spec,
                    "kind": "capability",
                    "capability_id": identity,
                    "operation_id": f"capability.{identity}",
                    "scope": f"capability.{identity}",
                    "method": "CAPABILITY",
                    "path": "",
                    "domain": tool_id,
                    "toolset": tool_id,
                    "summary": spec["description"],
                    "executable": True,
                    "approval_required": (tool_id, action) in approvals,
                }
            )
    return entries


def rank_available_employees(query: str, employees: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Rank authorized employees by relevance, then scoped verified history; missing evidence is neutral."""
    if not query:
        return sorted(employees, key=lambda row: str(row["employee_id"]))
    scores = capability_search_scores(
        query,
        (
            (str(row["employee_id"]), str(row.get("label", "")) + " "
             + str(row.get("description", "")), "")
            for row in employees
        ),
    )

    def rank(row):
        identity = str(row["employee_id"])
        history = (row.get("execution_facts") or {}).get("history") or {}
        return (-scores[identity], -historical_success_rate(history), identity)

    return [row for row in sorted(employees, key=rank) if scores[str(row["employee_id"])] > 0]


def discover_capabilities(
    context: dict[str, Any],
    *,
    query: str = "",
    limit: int = 200,
    include_execution_facts: bool = True,
) -> dict[str, Any]:
    """Discover current account grants; revocation and tenant changes are rechecked."""
    from app.infrastructure.auth.agent_mod_scope import _bound_actor

    try:
        _bound_actor(context)
        entries = capability_entries(context)
        employees = available_employees(context, include_execution_facts=include_execution_facts)
        term = str(query or "").strip().casefold()
        if term:
            scores = capability_search_scores(
                term,
                (
                    (entry["capability_id"], entry["description"], str(entry.get("owner_mod_id") or ""))
                    for entry in entries
                ),
            )
            scored = [(scores[entry["capability_id"]], entry) for entry in entries]
            history = capability_history_rates(
                context, {identity for identity, score in scores.items() if score > 0}
            ) if include_execution_facts else {}
            entries = [entry for score, entry in sorted(
                scored, key=lambda item: (
                    -item[0], -history.get(item[1]["capability_id"], 0.5), item[1]["capability_id"]
                )
            ) if score > 0]
            employees = rank_available_employees(term, employees)
        size = min(500, max(1, int(limit)))
        return {
            "success": True,
            "authority": "ToolActionSpecV2",
            "version": "2",
            "capability_count": len(entries),
            "capabilities": entries[:size],
            "truncated": len(entries) > size,
            "employees": employees[:size],
        }
    except RECOVERABLE_ERRORS:
        return {
            "success": False,
            "error_code": "capability_discovery_denied",
            "message": "无法读取当前账号可用能力，请重新登录或检查授权。",
            "capabilities": [],
            "employees": [],
        }


_WORDS = re.compile(r"[a-z0-9_]+|[\u3400-\u9fff]+")
_ALIASES = (
    ("商品数量", "商品总数"),
    ("商品个数", "商品总数"),
    ("商品总量", "商品总数"),
    ("市场有多少商品", "市场 商品总数"),
    ("市场有几个商品", "市场 商品总数"),
    ("商品有多少", "商品总数"),
    ("商品有几个", "商品总数"),
    ("交付情况", "交付统计"),
    ("客户交付进度", "客户交付"),
    ("销售单", "销售订单"),
    ("采购单", "采购订单"),
    ("存货", "库存"),
    ("考勤打卡", "考勤"),
    ("工资条", "薪资"),
    ("对账单", "对账"),
    ("售后工单", "售后服务"),
)
_GENERIC = frozenset({"查询", "统计", "查看", "请问", "一下", "多少", "帮我", "数量", "总数"})
# Strip conversational wrappers before Chinese bigram matching.
_QUERY_WRAPPERS = re.compile(r"请问|麻烦|帮我|给我|查一下|看一下|查询一下|查看一下|有多少|有几个|有几家|是多少")


# Business concepts are search vocabulary, not registered actions or permissions.
_DOMAIN_CONCEPTS = (
    ("库存", "存货", "仓里", "仓储", "仓库", "余量", "现货", "缺货", "inventory", "stock", "warehouse"),
    ("商品", "产品", "货品", "物料", "sku", "product", "goods", "material"),
    ("采购", "进货", "采买", "补货", "purchase", "procurement", "replenishment"),
    ("销售", "卖出", "销货", "sales", "sell"),
    ("交付", "履约", "客户上线", "客户实施", "delivery", "fulfillment", "onboarding"),
    ("出货", "发货", "寄出", "运单", "物流", "shipment", "shipping", "logistics"),
    ("客户", "客商", "买家", "customer", "client"),
    ("供应商", "供货商", "vendor", "supplier"),
    ("考勤", "出勤", "缺勤", "迟到", "打卡", "attendance", "timekeeping"),
    ("薪资", "工资", "薪酬", "payroll", "salary", "wage"),
    ("排班", "班次", "轮班", "shift", "roster", "schedule"),
    ("对账", "账单", "账务核对", "reconciliation", "statement"),
    ("发票", "开票", "票据", "invoice", "billing"),
    ("售后", "维修工单", "客诉", "after-sales", "support_ticket"),
    ("市场", "商店", "商城", "上架", "market", "marketplace", "store"),
    ("员工", "同事", "人员", "岗位", "employee", "staff", "personnel"),
    ("文档", "文件", "报告", "document", "report", "file"),
    ("表格", "工作簿", "电子表格", "excel", "spreadsheet", "workbook"),
    ("预订", "预约", "订房", "booking", "reservation"),
)
_ACTION_CONCEPTS = (
    ("查询", "查看", "查找", "读取", "看看", "检索", "read", "query", "get", "list", "search"),
    ("统计", "总览", "汇总", "合计", "多少", "几个", "几件", "overview", "count", "total", "aggregate"),
    ("新建", "新增", "创建", "录入", "登记", "create", "add", "register"),
    ("修改", "更新", "调整", "更正", "update", "edit", "correct"),
    ("导出", "下载", "export", "download"),
    ("导入", "上传", "import", "upload"),
    ("核验", "核对", "校验", "复核", "verify", "validate", "check"),
)


def _concept_ids(text: str, groups: tuple[tuple[str, ...], ...]) -> set[int]:
    words = set(re.findall(r"[a-z0-9]+", text))
    return {
        index
        for index, aliases in enumerate(groups)
        if any(
            alias in words if alias.isascii() and alias.isalnum() else alias in text
            for alias in aliases
        )
    }


def historical_success_rate(history: dict) -> float:
    """Neutral for missing evidence; smooth small observed samples."""
    completed = history.get("verified_completed")
    failed = history.get("failed")
    if (
        history.get("status") == "observed"
        and type(completed) is int and completed >= 0
        and type(failed) is int and failed >= 0
        and completed + failed > 0
    ):
        return (completed + 1) / (completed + failed + 2)
    return 0.5


def _normalize(value: str) -> str:
    text = unicodedata.normalize("NFKC", value).casefold()
    for source, target in _ALIASES:
        text = text.replace(source, target)
    return text.strip()


def _terms(value: str) -> set[str]:
    terms: set[str] = set()
    for word in _WORDS.findall(value):
        if word.isascii() or len(word) == 1:
            terms.add(word)
        else:
            terms.update(word[i:i + 2] for i in range(len(word) - 1))
    return terms - _GENERIC or terms


def capability_search_score(
    query: str, identity: str, description: str, *, domain: str = ""
) -> int:
    """Exact identity/phrase first, then domain concepts and lexical coverage.

    No embedding/model call, no authorization caching, no popularity override.
    A nonpositive result is not a candidate for a nonempty query.
    """
    query = _normalize(query)[:200]
    identity = _normalize(identity)
    text = f"{identity} {_normalize(description)} {_normalize(domain)}"
    if not query:
        return 0
    if query == identity:
        return 1000
    if query in text:
        return 100 + len(query)
    content = _QUERY_WRAPPERS.sub(" ", query)
    terms = _terms(content) or _terms(query)
    matches = {term for term in terms if term in text}
    domains = _concept_ids(query, _DOMAIN_CONCEPTS) & _concept_ids(text, _DOMAIN_CONCEPTS)
    if not matches and not domains:
        return 0
    actions = _concept_ids(query, _ACTION_CONCEPTS) & _concept_ids(text, _ACTION_CONCEPTS)
    # Action concepts alone cannot turn an unrelated domain into a match.
    return min(
        99, 10 * len(matches) + sum(len(term) for term in matches)
        + 24 * len(domains) + 6 * len(actions),
    )


# Cache immutable descriptor vectors only; never cache task queries or authority.
_VECTOR_LIMIT = 1024
_VECTOR_CACHE: OrderedDict[tuple[str, str], list[float]] = OrderedDict()
_VECTOR_LOCK = Lock()
_SEMANTIC_MIN = 0.80


def _semantic_scores(query: str, descriptors: dict[str, str]) -> dict[str, float]:
    """Reuse the host's already-loaded local model without external disclosure."""
    from app.infrastructure.llm.embedding_service import get_default_embedding_service

    try:
        service = get_default_embedding_service()
        if service is None or service.mode not in {"local", "fastembed"}:
            return {}
        vectors = service.embed_cached_local([query])
        if len(vectors) != 1 or not vectors[0]:
            return {}
        query_vector = vectors[0]
        if not all(map(math.isfinite, query_vector)):
            return {}
        fingerprint = service.embedding_fingerprint
        missing: dict[str, str] = {}
        found: dict[str, list[float]] = {}
        with _VECTOR_LOCK:
            for identity, descriptor in descriptors.items():
                key = (fingerprint, descriptor)
                vector = _VECTOR_CACHE.get(key)
                if vector is None:
                    missing[identity] = descriptor
                else:
                    _VECTOR_CACHE.move_to_end(key)
                    found[identity] = vector
        pending = list(missing.items())
        for start in range(0, len(pending), 64):
            batch = pending[start:start + 64]
            values = service.embed_cached_local([description for _, description in batch])
            if len(values) != len(batch):
                continue
            with _VECTOR_LOCK:
                for (identity, descriptor), vector in zip(batch, values):
                    if len(vector) != len(query_vector) or not all(map(math.isfinite, vector)):
                        continue
                    found[identity] = vector
                    key = (fingerprint, descriptor)
                    _VECTOR_CACHE[key] = vector
                    _VECTOR_CACHE.move_to_end(key)
                while len(_VECTOR_CACHE) > _VECTOR_LIMIT:
                    _VECTOR_CACHE.popitem(last=False)
        result = {}
        for identity, vector in found.items():
            similarity = cosine_similarity(query_vector, vector)
            if math.isfinite(similarity) and similarity >= _SEMANTIC_MIN:
                result[identity] = similarity
        return result
    except RECOVERABLE_ERRORS + (RuntimeError, TypeError, OverflowError):
        return {}


def capability_search_scores(
    query: str, candidates: Iterable[tuple[str, str, str]]
) -> dict[str, int]:
    """Hybrid search: lexical priority, dense paraphrase recall, no grants."""
    rows = list(candidates)
    query = str(query or "").strip()[:200]
    lexical = {
        identity: capability_search_score(query, identity, description, domain=domain)
        for identity, description, domain in rows
    }
    if not query or not rows or any(score == 1000 for score in lexical.values()):
        return lexical
    # Only descriptions, never task data or tool inputs, are indexed.
    descriptors = {
        identity: f"{identity} {description} {domain}"[:1000]
        for identity, description, domain in rows
    }
    for identity, similarity in _semantic_scores(query, descriptors).items():
        old = lexical[identity]
        if old >= 100:
            continue
        semantic = 20 + int(40 * (min(1.0, similarity) - _SEMANTIC_MIN) / (1 - _SEMANTIC_MIN))
        lexical[identity] = min(99, max(old, semantic) + (8 if old else 0))
    return lexical


def capability_contract(spec: ToolActionSpecV2) -> dict[str, Any]:
    """Project only the published fields of an already-authorized contract."""
    return {
        key: getattr(spec, key)
        for key in (
            "tool_id", "action", "description", "input_schema", "output_schema",
            "schema_digest", "read_only", "read_only_if_unset", "risk", "idempotent",
            "required_params", "timeout_seconds", "approval_required",
        )
    }
