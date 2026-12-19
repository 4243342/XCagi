"""Step failures that may be shown verbatim to the end user.

Tool errors stay behind the generic "详细信息已记录" message by default; only
error codes whose message is produced by our own code for the user are listed.
"""

from __future__ import annotations

from typing import Any

_USER_FACING_CODES = frozenset(
    {
        "unresolved_param_reference",
        "tool_permission_denied",
        # 让用户看到「需要平台管理员权限」，而不是笼统的「详细信息已记录」。
        "employee_host_admin_required",
        # ELT 的消息由本项目产出，直接告诉用户是编号失效、结构过旧还是缺文件。
        "ELT_NOT_FOUND",
        "ELT_SCHEMA_OUTDATED",
        "elt_file_path_required",
        "elt_preview_not_ready",
        "elt_companion_incomplete",
        "elt_execute_batch_incomplete",
        "elt_center_disabled",
        "tool_worker_exited",
    }
)
_INVENTORY_GUIDANCE = {
    "inventory_insufficient_stock": "库存不足或无库存记录，请前往「库存管理 → 入库」为该产品办理入库后重试。",
    "inventory_warehouse_missing": "当前企业没有可用仓库，请先在「库存管理」点击「初始化默认仓库」，再为产品入库后重试。",
}
_HOST_CODE_GUIDANCE = {
    "execution_mode_plan_blocked": "当前会话处于方案（只读）模式，尚未执行写入操作。如需继续执行，请明确发出「开始执行」指令或点击执行操作。",
    "tool_rate_limited": "该工具调用过于频繁，本次操作尚未开始，请稍候片刻后重试。",
    "tool_rate_limit_backend_unavailable": "工具限流服务暂不可用，本次操作未执行，请稍后重试。",
    "tool_concurrency_limited": "当前并发任务已达上限，本次操作尚未开始，请稍候片刻后重试。",
    "tool_admission_timeout": "工具排队等待超时，本次操作尚未开始，请稍后重试。",
    "tool_circuit_open": "该工具暂时处于熔断保护状态，本次操作尚未开始，请稍后再试。",
    "tool_unavailable": "目标工具服务暂时不可用，请稍后重试；若持续失败，请检查对应服务或插件状态。",
    "tool_timeout_unknown": "工具执行超时，结果尚未确认。如涉及数据写入，请先核对原任务或业务记录，勿重复提交。",
    "tool_deadline_expired": "本次调用已超出时间预算，未继续执行。请缩小单次任务范围或稍后重试。",
    "tool_cancelled": "工具执行已被取消，未继续后续步骤。",
    "tool_execution_interrupted": "工具执行中途中断，结果尚未确认。请先核对原任务回执，勿重复提交。",
    "tool_worker_incomplete": "工具执行进程异常结束，未返回完整结果。请先核对原任务状态后再决定是否重试。",
    "schema_validation_failed": "工具调用参数不符合接口格式要求，请补充或修正输入信息后重试。",
    "schema_changed": "工具接口定义已更新，原参数已失效。请重新发起任务或刷新后再试。",
    "tool_entry_unsupported": "当前运行环境不支持该工具入口，请检查对应模块是否已安装并启用。",
    "unknown_tool_action": "未找到对应的工具动作，请确认相关模块已安装并处于启用状态。",
    "mutation_blocked": "当前环境或策略不允许执行该写入操作，操作已安全拦截。",
    "preview_required": "该操作需要先完成预览确认后再执行，请先执行预览步骤。",
    "PRODUCTS_REQUIRED": "缺少有效的产品明细信息，请补充产品名称、数量或规格后重试。",
    "employee_gate_denied": "当前员工岗位未获授权执行该工具动作，请联系管理员检查员工权限配置。",
    "mod_authorization_invalid": "当前账号或租户对对应扩展模块的授权无效或已失效，请检查模块订阅与权限。",
    "invalid_tenant_context": "当前租户或工作空间上下文无效，请切换正确的工作空间或重新登录后重试。",
    "approval_scope_changed": "审批内容或上下文已发生变化，原审批凭据已失效，请重新发起审批。",
    "budget_exceeded": "本轮任务已达到执行预算上限，已停止继续执行。请查看原任务进度与已完成的步骤。",
    "result_verification_required": "操作结果尚未通过独立核验，请先查看原任务与业务记录确认后再继续。",
    "customer_deleted": "目标客户不存在或已被删除，无法继续写入关联记录。",
    "stale_observation": "依赖的上下文快照已过期，请刷新后重试当前操作。",
}


def public_step_error(step: Any, *, allow_reference_message: bool = True) -> str:
    output = getattr(step, "output", None)
    output = output if isinstance(output, dict) else {}
    code = str(output.get("error_code") or "")
    if getattr(step, "tool_id", "") == "inventory" and getattr(step, "action", "") == "stock_out":
        if guidance := _INVENTORY_GUIDANCE.get(code):
            return guidance
    if (getattr(step, "tool_id", ""), getattr(step, "action", "")) in {
        ("shipment_orders", "generate"),
        ("shipment_records", "create"),
        ("business_event", "shipment_create"),
    }:
        from app.domain.shipment.shipment_quantities import shipment_quantity_hint

        if hint := shipment_quantity_hint(code):
            return hint
    if allow_reference_message and code in _USER_FACING_CODES:
        return str(output.get("message") or "")[:500]
    if guidance := _HOST_CODE_GUIDANCE.get(code):
        return guidance
    return ""


def public_run_error(run: Any) -> str:
    for step in getattr(run, "steps", []) or []:
        if getattr(step, "status", "") in {"failed", "blocked", "timed_out"} and (
            text := public_step_error(step)
        ):
            return text
    return ""
