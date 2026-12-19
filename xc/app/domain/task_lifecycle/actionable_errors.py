"""Unified, secret-safe ActionableError contract for agent runtime surfaces.

Every user-visible failure should tell the user four clear things:
- `error_code`: stable machine-readable code
- `stage`: which lifecycle stage failed (routing/permission/tool/model/verify/budget/runtime)
- `user_reason`: plain, honest Chinese explanation (no raw tracebacks or secrets)
- `next_action`: concrete next step the user or host can take
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

ErrorStage = Literal[
    "routing",
    "permission",
    "tool",
    "model",
    "verify",
    "budget",
    "runtime",
]

NextAction = Literal[
    "retry",
    "wait_and_retry",
    "reauth",
    "grant_permission",
    "switch_model",
    "open_task",
    "narrow_request",
    "check_version",
]

DEFAULT_FALLBACK_REASON = "运行未完成，原任务和执行回执已保留，请打开原任务查看详情"


@dataclass(frozen=True, slots=True)
class ActionableError:
    error_code: str
    stage: ErrorStage
    user_reason: str
    next_action: NextAction
    retryable: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "error_code": self.error_code,
            "stage": self.stage,
            "user_reason": self.user_reason,
            "next_action": self.next_action,
            "retryable": self.retryable,
        }


_ERROR_CATALOG: dict[str, tuple[ErrorStage, str, NextAction, bool]] = {
    "xiaox_timeout": (
        "runtime",
        "任务执行超过原定时限已安全中断，已保留已完成回执",
        "open_task",
        False,
    ),
    "runtime_component_unavailable": (
        "runtime",
        "运行组件加载失败，请核对当前桌面服务版本",
        "check_version",
        False,
    ),
    "runtime_event_conflict": (
        "runtime",
        "任务事件序列与持久化记录不一致，已拒绝覆盖并保留原任务",
        "open_task",
        False,
    ),
    "reconciliation_required": (
        "tool",
        "上一步执行结果暂未确认，已停止自动重发，请先核对原任务回执",
        "open_task",
        False,
    ),
    "cancelled": (
        "runtime",
        "任务已按请求取消，已完成部分保留原回执",
        "open_task",
        False,
    ),
    "paused": (
        "runtime",
        "任务已暂停，可从原任务继续",
        "open_task",
        False,
    ),
    "run_inactive": (
        "runtime",
        "原任务当前不在可续跑状态，请先查看原任务进度",
        "open_task",
        False,
    ),
    "request_conflict": (
        "runtime",
        "请求标识与原任务不一致，已拒绝写入以防止误覆盖",
        "open_task",
        False,
    ),
    "hierarchy_invalid": (
        "verify",
        "原任务层级证据无法核对，暂不宣称完成",
        "open_task",
        False,
    ),
    "goal_verification_budget_exhausted": (
        "budget",
        "原任务剩余核验预算不足，无法继续自动复检",
        "narrow_request",
        False,
    ),
    "goal_verification_invalid_gap": (
        "verify",
        "原核验缺口尚未满足自动补偿条件，请查看原任务核对缺口",
        "open_task",
        False,
    ),
    "verification_budget_insufficient": (
        "budget",
        "原任务预算不足以同时覆盖执行与独立核验",
        "narrow_request",
        False,
    ),
    "model_rate_limited": (
        "model",
        "当前模型服务限流，请稍后重试或切换同账号备用模型",
        "wait_and_retry",
        True,
    ),
    "model_timeout": (
        "model",
        "模型响应超时，已保留原请求键，请勿盲目重复提交写入",
        "retry",
        True,
    ),
    "model_unavailable": (
        "model",
        "当前所选模型暂不可用，请稍后重试或切换同账号已验收模型",
        "switch_model",
        True,
    ),
    "model_auth_failed": (
        "permission",
        "模型或账号登录凭据无效/已过期，请重新登录后再试",
        "reauth",
        False,
    ),
    "permission_denied": (
        "permission",
        "当前账号没有执行该操作的授权，请联系管理员确认权限范围",
        "grant_permission",
        False,
    ),
    "unsupported_data_source": (
        "routing",
        "当前系统未接入该数据源，无法直接查询",
        "narrow_request",
        False,
    ),
    "tool_rate_limited": (
        "tool",
        "目标工具请求过于频繁，请稍后重试",
        "wait_and_retry",
        True,
    ),
    "tool_concurrency_limited": (
        "tool",
        "目标工具并发已满，请稍后重试",
        "wait_and_retry",
        True,
    ),
    "tool_admission_timeout": (
        "tool",
        "等待工具执行许可超时，请稍后重试",
        "retry",
        True,
    ),
}


def resolve_actionable_error(
    error_code: str,
    *,
    raw_message: str = "",
    allow_passthrough: bool = False,
    outcome_unknown: bool = False,
    default_stage: ErrorStage = "runtime",
) -> ActionableError:
    """Map a host error code into a structured, user-actionable contract.

    Never echoes arbitrary exception text unless the caller explicitly sets
    `allow_passthrough=True` for host-authored messages (such as `react_*` codes).
    """
    code = str(error_code or "xiaox_runtime_failed").strip() or "xiaox_runtime_failed"
    if outcome_unknown:
        return ActionableError(
            error_code=code,
            stage="tool",
            user_reason="通信中断，暂无法确认上一步是否已执行，请先打开原任务核对回执",
            next_action="open_task",
            retryable=False,
        )
    if allow_passthrough and raw_message.strip():
        return ActionableError(
            error_code=code,
            stage="verify" if code.startswith("react_") else default_stage,
            user_reason=raw_message.strip()[:240],
            next_action="open_task",
            retryable=False,
        )
    if code in _ERROR_CATALOG:
        stage, reason, next_action, retryable = _ERROR_CATALOG[code]
        return ActionableError(
            error_code=code,
            stage=stage,
            user_reason=reason,
            next_action=next_action,
            retryable=retryable,
        )
    if code.startswith(("goal_verification_", "verification_")):
        return ActionableError(
            error_code=code,
            stage="verify",
            user_reason="独立核验未通过或条件不足，已保留原任务回执，请打开原任务查看缺口",
            next_action="open_task",
            retryable=False,
        )
    if code.startswith("model_"):
        return ActionableError(
            error_code=code,
            stage="model",
            user_reason="模型调用未完成，请稍后重试或切换同账号其他已验收模型",
            next_action="switch_model",
            retryable=False,
        )
    if code.startswith(("auth_", "permission_")):
        return ActionableError(
            error_code=code,
            stage="permission",
            user_reason="当前登录状态或授权不足以完成该操作，请核对账号权限",
            next_action="grant_permission",
            retryable=False,
        )
    return ActionableError(
        error_code=code,
        stage=default_stage,
        user_reason=DEFAULT_FALLBACK_REASON,
        next_action="open_task",
        retryable=False,
    )
