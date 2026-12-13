"""Select a professional skill within the authenticated management employee run."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from app.application.employee_runtime.loader import verify_direct_python_pack_trust
from app.infrastructure.auth.agent_mod_scope import _bound_actor
from app.mod_sdk.duty_roster import load_duty_roster_document
from app.mod_sdk.product_plane import company_duty_session, is_enterprise_client_plane


def load_management_skill(
    employee_id: str, pack: dict[str, Any], skill: str, context: dict[str, Any]
) -> tuple[dict[str, Any], Path]:
    owners = load_duty_roster_document().get("management_skill_owners", {})
    if (
        not isinstance(skill, str)
        or owners.get(skill) != employee_id
        or pack["pack_id"] != employee_id
        or (is_enterprise_client_plane() and not company_duty_session(employee_id, context))
        or not context.get("run_id")
        or not context.get("_actor_authorization")
    ):
        raise ValueError("管理技能与当前运行或员工不匹配")
    actor = _bound_actor(context)
    from app.application.admin_control.cron_authority import scoped_occurrence

    if actor.role != "admin" or actor.tier != "admin" or (
        actor.tenant_id is not None and not scoped_occurrence(employee_id, context, skill=skill)
    ):
        raise ValueError("管理技能需要平台管理端任务授权")
    owner_root = Path(pack["pack_dir"]).resolve()
    if not verify_direct_python_pack_trust(owner_root, context=context)[0]:
        raise ValueError("管理技能所属员工包未通过信任校验")
    directory = owner_root / "management_skills" / skill
    contract_file = directory / "contract.json"
    if contract_file.resolve() != contract_file:
        raise ValueError("管理技能合同路径无效")
    contract = json.loads(contract_file.read_text(encoding="utf-8"))
    if contract.get("id") != employee_id:
        raise ValueError("管理技能合同与执行身份不一致")
    module = contract["module"]
    if not isinstance(module, str) or not module.isidentifier():
        raise ValueError("管理技能入口无效")
    rel = Path("backend", "employees", module + ".py")
    # Signed formal employee archives contain the module. Source checkouts share
    # the exact market implementation without loading an installed market override.
    implementation = directory
    if not (implementation / rel).exists():
        host = Path(__file__).resolve().parents[3]
        if owner_root not in {
            host / layer / "_employees" / employee_id for layer in ("mods_admin", "mods")
        }:
            raise ValueError("已安装的管理端员工包缺少所属技能实现")
        implementation = host / "mods" / "employees" / ("store-" + skill)
    entry = implementation / rel
    if (
        entry.resolve() != entry
        or hashlib.sha256(entry.read_bytes()).hexdigest() != contract["module_sha256"]
    ):
        raise ValueError("管理技能实现与所属员工的合同摘要不匹配")
    return contract, implementation


def verify_management_call(
    employee_id: str, task: str, payload: dict[str, Any], context: dict[str, Any]
) -> dict[str, Any]:
    """Bind the requested employee/skill and business input to the original XiaoX SQL call."""
    from app.application.agent_orchestrator.run_repository import get_agent_run_repository
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run
    from app.application.agent_runtime.verification_budget import _owned_time_child
    from app.infrastructure.xiaox.binding import canonical_digest

    if not context.get("run_id") or not context.get("_actor_authorization"):
        raise ValueError("管理端员工必须由小X的当前任务派工")
    actor = _bound_actor(context)
    if (
        actor.role != "admin"
        or actor.tier != "admin"
        or (actor.tenant_id is not None and not company_duty_session(employee_id, context))
        or context.get("_mod_authorization")
    ):
        raise ValueError("管理端派工需要平台管理员身份")
    repo = get_agent_run_repository()
    if not isinstance(repo, SQLAlchemyAgentRunRepository):
        raise ValueError("管理端派工需要已持久化的原任务记录")
    child = repo.get(str(context["run_id"]))
    if child is None or child.status != "running" or str(child.user_id) != str(actor.id):
        raise ValueError("管理端员工任务未在原账本中运行")
    step = next((item for item in child.steps if item.step_id == context.get("step_id")), None)
    active = next(
        (item for item in child.tool_calls if item.call_id == context.get("call_id")), None
    )
    if (
        step is None
        or active is None
        or (step.tool_id, step.action) not in {("employee", "execute"), ("employee", "context")}
        or (active.step_id, active.node_id, active.tool_id, active.action)
        != (step.step_id, step.node_id, step.tool_id, step.action)
        or active.status != "running"
        or step.status != "running"
        or active.params != step.params
        or step.params.get("employee_id") != employee_id
        or str(step.params.get("task") or "").strip() != task.strip()
    ):
        raise ValueError("管理端员工与当前执行步骤不匹配")
    # The workflow adapter sets these transport projections from the host.
    transport = {
        "source",
        "invoke_mode",
        "mode",
        "client_surface",
        "root_employee_id",
        "skip_collaboration",
        "upstream_outputs",
    }
    saved_input = step.params.get("input") or {}
    expected = {k: v for k, v in saved_input.items() if k not in transport}
    provided = {k: v for k, v in payload.items() if k not in transport}
    if "user_message" not in expected:
        provided.pop("user_message", None)
    if expected != provided:
        raise ValueError("管理端员工输入与原派工记录不一致")
    original = child.metadata.get("runtime_context") or {}
    if original.get("_actor_authorization") != context.get("_actor_authorization"):
        raise ValueError("管理端员工的原账号授权不匹配")
    parent = repo.get(str(original.get("parent_run_id") or ""))
    if (
        step.action == "context"
        and original.get("employee_collaboration_run") is True
        and parent is not None
    ):
        if (
            not child.plan_id.startswith("emp-collab-")
            or child.user_id != parent.user_id
            or tenant_id_of_run(child) != tenant_id_of_run(parent)
            or mod_id_of_run(child) != mod_id_of_run(parent)
        ):
            raise ValueError("管理端技能协作上下文未绑定到原派工")
        child = parent
        original = child.metadata.get("runtime_context") or {}
        parent = repo.get(str(original.get("parent_run_id") or ""))
    if (
        parent is None
        or parent.intent != "xiaox.runtime"
        or parent.metadata.get("runtime_type") != "xiaox"
    ):
        raise ValueError("管理端员工缺少小X主控派工记录")
    if not child.steps:
        raise ValueError("小X派工缺少原动作")
    if len(child.steps) != 1:
        from app.application.agent_orchestrator.run_models import active_plan_steps

        if (
            not child.metadata.get("plan_revision")
            or step not in active_plan_steps(child)
            or "management_dispatch_sha256" in parent.metadata
        ):
            raise ValueError("管理端员工任务未绑定小X核准的当前计划")

    bound = child.steps[0]
    if "management_dispatch_sha256" in parent.metadata and (
        (bound.tool_id, bound.action) != ("employee", "execute")
        or canonical_digest(bound.params) != parent.metadata["management_dispatch_sha256"]
    ):
        raise ValueError("管理端派工与小X登记的原始委托不一致")
    fingerprint = canonical_digest(
        {"tool_id": bound.tool_id, "action": bound.action, "params": bound.params}
    )
    calls = (parent.metadata.get("xiaox_runtime") or {}).get("calls", {})
    if not any(
        call.get("fingerprint") == fingerprint and _owned_time_child(parent, child, call)
        for call in calls.values()
    ):
        raise ValueError("管理端员工派工未绑定小X的原工具调用")
    return dict(saved_input)


def management_role_context(
    employee_id: str,
    skill_id: str | None,
    owner_root: Path,
    manifest: dict[str, Any],
    payload: dict[str, Any],
    context: dict[str, Any],
) -> dict[str, Any] | None:
    """Read a reciprocal duty declaration from the verified owner for an admitted context step."""
    from app.application.employee_runtime.chat_results import is_collaboration_context_payload
    from app.mod_sdk.duty_roster import all_planned_duty_employee_ids

    if (
        employee_id not in all_planned_duty_employee_ids()
        or context.get("employee_collaboration_run") is not True
        or not is_collaboration_context_payload(payload)
        or payload.get("management_context_source") != "declared_duties"
    ):
        return None
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest

    if not verify_direct_python_pack_trust(owner_root, context=context)[0]:
        return {"success": False, "error_code": "management_context_untrusted"}
    return {
        "success": True,
        "employee_id": employee_id,
        "management_skill_id": skill_id,
        "source": "management_contract_read",
        "read_only": True,
        "side_effects": [],
        "role_context": {
            "name": manifest.get("name"),
            "description": manifest.get("description"),
            "capabilities": (manifest.get("employee") or {}).get("capabilities", []),
            "declared_dependencies": manifest.get("management_skill_dependencies", []),
            "contract_sha256": canonical_digest(manifest),
        },
    }


def management_dispatch_input(
    employee_id: str,
    task: str,
    payload: dict[str, Any],
    context: dict[str, Any],
    pack_entry: str | None,
) -> dict[str, Any]:
    """Return the original business fields of the authenticated management work order."""
    from app.mod_sdk.duty_roster import all_planned_duty_employee_ids

    if employee_id not in all_planned_duty_employee_ids():
        return {}
    if is_enterprise_client_plane():
        from app.node_role import company_platform_host

        if not company_platform_host():
            return {}
        if not company_duty_session(employee_id, context):
            raise ValueError("管理岗位需要当前公司主机的平台管理员授权")
    if pack_entry:
        raise ValueError("管理端员工由小X选择合同执行入口")
    business_input = verify_management_call(employee_id, task, payload, context)
    business_input.pop("management_skill_id", None)
    return business_input
